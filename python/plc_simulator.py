"""
PLC / PCB simulatoru - saf socket ile Modbus TCP slave (server).

Neden kutuphane kullanmiyoruz: Modbus TCP cok basit bir protokol ve
pymodbus'in server/datastore API'si surumden surume degisiyor. Burada
protokolu acikca gormek hem simulatoru saglam kilar hem de gomulu
taraftaki (PLC / STM32 / ESP32) ekiple ayni dili konusmayi saglar.

--------------------------------------------------------------------------
MODBUS TCP CERCEVESI (ADU)
--------------------------------------------------------------------------
  MBAP Header (7 byte)              PDU
  +------+------+------+------+   +------+---------------+
  | TID  | PID  | LEN  | UID  |   |  FC  |     DATA      |
  |  2B  |  2B  |  2B  |  1B  |   |  1B  |     N byte    |
  +------+------+------+------+   +------+---------------+

  TID = Transaction ID  : istekle cevabi eslestirir (client belirler)
  PID = Protocol ID     : Modbus icin daima 0
  LEN = Length          : bu alandan SONRAKI byte sayisi (UID + PDU)
  UID = Unit / Slave ID : TCP'de genelde 1; RTU gateway arkasinda cihaz no

Tum sayilar big-endian (network byte order).

Fonksiyon kodlari:
  0x01 Read Coils            -> kilit rolelerinin durumu (okuma/yazma cikis)
  0x02 Read Discrete Inputs  -> kapak sensorleri (salt okunur giris)
  0x03 Read Holding Registers-> ayarlar, heartbeat (okuma/yazma 16-bit)
  0x04 Read Input Registers  -> firmware surumu, hata kodu (salt okunur)
  0x05 Write Single Coil     -> KILIDI AC  (0xFF00 = ON, 0x0000 = OFF)
  0x06 Write Single Register -> tek ayar yaz
  0x0F Write Multiple Coils
  0x10 Write Multiple Registers

Hata cevabi: FC | 0x80, ardindan 1 byte exception kodu
  01 = gecersiz fonksiyon, 02 = gecersiz adres, 03 = gecersiz deger

--------------------------------------------------------------------------
SIMULASYON DAVRANISI
--------------------------------------------------------------------------
  - Coil 0..15 yazildiginda ilgili raf kilidi acilir
  - Kilit acilinca kapak sensoru (discrete input) 1 olur
  - KAPAK_ACIK_KALMA_SN sonra sensor 0'a doner (kullanici kapagi kapatti)

Calistirma:
    python plc_simulator.py
"""

from __future__ import annotations

import logging
import socketserver
import struct
import threading
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("plc-sim")

HOST = "127.0.0.1"
PORT = 5020            # 502 Windows'ta yonetici hakki ister; testte 5020
UNIT_ID = 1
RAF_SAYISI = 16
KAPAK_ACIK_KALMA_SN = 3.0   # simulasyonda kullanici bu kadar sonra kapagi kapatir

ADRES_ALANI = 512      # her tablo icin adres sayisi

# Exception kodlari
EXC_GECERSIZ_FONKSIYON = 0x01
EXC_GECERSIZ_ADRES = 0x02
EXC_GECERSIZ_DEGER = 0x03


class ModbusHata(Exception):
    """Modbus exception cevabi dondurulecek durum."""

    def __init__(self, kod: int) -> None:
        super().__init__(f"modbus exception {kod}")
        self.kod = kod


# --------------------------------------------------------------------------
# Veri tablolari (gercek PLC'nin bellek alani)
# --------------------------------------------------------------------------

class VeriDeposu:
    """Dort Modbus tablosu + thread guvenligi."""

    def __init__(self) -> None:
        self.kilit = threading.RLock()
        self.coils = [False] * ADRES_ALANI            # kilit roleleri, buzzer
        self.discrete_inputs = [False] * ADRES_ALANI  # kapak sensorleri, acil stop
        self.holding = [0] * ADRES_ALANI              # ayarlar, heartbeat
        self.input_regs = [0] * ADRES_ALANI           # firmware surum, hata kodu

        self.input_regs[0] = 101   # IR 0: firmware surum 1.01

    def _dilim(self, tablo: list, adres: int, adet: int) -> list:
        if adet < 1 or adres < 0 or adres + adet > ADRES_ALANI:
            raise ModbusHata(EXC_GECERSIZ_ADRES)
        return tablo[adres:adres + adet]

    def coil_oku(self, adres: int, adet: int) -> list[bool]:
        with self.kilit:
            return self._dilim(self.coils, adres, adet)

    def discrete_oku(self, adres: int, adet: int) -> list[bool]:
        with self.kilit:
            return self._dilim(self.discrete_inputs, adres, adet)

    def holding_oku(self, adres: int, adet: int) -> list[int]:
        with self.kilit:
            return self._dilim(self.holding, adres, adet)

    def input_reg_oku(self, adres: int, adet: int) -> list[int]:
        with self.kilit:
            return self._dilim(self.input_regs, adres, adet)

    def coil_yaz(self, adres: int, degerler: list[bool]) -> None:
        with self.kilit:
            if adres < 0 or adres + len(degerler) > ADRES_ALANI:
                raise ModbusHata(EXC_GECERSIZ_ADRES)
            self.coils[adres:adres + len(degerler)] = degerler

    def holding_yaz(self, adres: int, degerler: list[int]) -> None:
        with self.kilit:
            if adres < 0 or adres + len(degerler) > ADRES_ALANI:
                raise ModbusHata(EXC_GECERSIZ_ADRES)
            self.holding[adres:adres + len(degerler)] = degerler

    def sensor_ayarla(self, adres: int, deger: bool) -> None:
        """Sadece simulasyon icin: fiziksel giris degisimini taklit eder."""
        with self.kilit:
            self.discrete_inputs[adres] = deger


DEPO = VeriDeposu()


# --------------------------------------------------------------------------
# PDU isleme
# --------------------------------------------------------------------------

def _bitleri_paketle(bitler: list[bool]) -> bytes:
    """Modbus bit paketleme: ilk bit en dusuk anlamli bitte (LSB first)."""
    byte_sayisi = (len(bitler) + 7) // 8
    cikti = bytearray(byte_sayisi)
    for i, bit in enumerate(bitler):
        if bit:
            cikti[i // 8] |= 1 << (i % 8)
    return bytes(cikti)


def _bitleri_coz(veri: bytes, adet: int) -> list[bool]:
    return [bool(veri[i // 8] & (1 << (i % 8))) for i in range(adet)]


def pdu_isle(pdu: bytes) -> bytes:
    """Gelen PDU'yu isler, cevap PDU'sunu dondurur."""
    if not pdu:
        raise ModbusHata(EXC_GECERSIZ_FONKSIYON)

    fc = pdu[0]
    govde = pdu[1:]

    # --- Okuma fonksiyonlari ---
    if fc in (0x01, 0x02, 0x03, 0x04):
        if len(govde) < 4:
            raise ModbusHata(EXC_GECERSIZ_DEGER)
        adres, adet = struct.unpack(">HH", govde[:4])

        if fc == 0x01:
            return bytes([fc, (adet + 7) // 8]) + _bitleri_paketle(DEPO.coil_oku(adres, adet))
        if fc == 0x02:
            return bytes([fc, (adet + 7) // 8]) + _bitleri_paketle(DEPO.discrete_oku(adres, adet))

        regler = DEPO.holding_oku(adres, adet) if fc == 0x03 else DEPO.input_reg_oku(adres, adet)
        return bytes([fc, adet * 2]) + struct.pack(f">{adet}H", *regler)

    # --- 0x05 Write Single Coil ---
    if fc == 0x05:
        adres, deger = struct.unpack(">HH", govde[:4])
        if deger not in (0x0000, 0xFF00):
            raise ModbusHata(EXC_GECERSIZ_DEGER)
        DEPO.coil_yaz(adres, [deger == 0xFF00])
        return pdu[:5]   # istek aynen yankilanir

    # --- 0x06 Write Single Register ---
    if fc == 0x06:
        adres, deger = struct.unpack(">HH", govde[:4])
        DEPO.holding_yaz(adres, [deger])
        return pdu[:5]

    # --- 0x0F Write Multiple Coils ---
    if fc == 0x0F:
        adres, adet, byte_sayisi = struct.unpack(">HHB", govde[:5])
        DEPO.coil_yaz(adres, _bitleri_coz(govde[5:5 + byte_sayisi], adet))
        return bytes([fc]) + struct.pack(">HH", adres, adet)

    # --- 0x10 Write Multiple Registers ---
    if fc == 0x10:
        adres, adet, byte_sayisi = struct.unpack(">HHB", govde[:5])
        degerler = list(struct.unpack(f">{adet}H", govde[5:5 + byte_sayisi]))
        DEPO.holding_yaz(adres, degerler)
        return bytes([fc]) + struct.pack(">HH", adres, adet)

    raise ModbusHata(EXC_GECERSIZ_FONKSIYON)


# --------------------------------------------------------------------------
# TCP sunucusu
# --------------------------------------------------------------------------

class ModbusTcpHandler(socketserver.BaseRequestHandler):

    def _tam_oku(self, n: int) -> bytes | None:
        tampon = b""
        while len(tampon) < n:
            parca = self.request.recv(n - len(tampon))
            if not parca:
                return None      # karsi taraf kapatti
            tampon += parca
        return tampon

    def handle(self) -> None:
        log.info("Baglanti: %s", self.client_address)
        while True:
            baslik = self._tam_oku(7)          # MBAP header
            if baslik is None:
                break
            tid, pid, uzunluk, uid = struct.unpack(">HHHB", baslik)
            if pid != 0:
                log.warning("Modbus disi protocol id: %s", pid)
                break

            if uzunluk < 2:                    # UID + en az 1 byte PDU olmali
                log.warning("Gecersiz MBAP uzunlugu: %s", uzunluk)
                break

            pdu = self._tam_oku(uzunluk - 1)   # uzunluk UID'i de sayar
            if pdu is None:
                break

            try:
                cevap_pdu = pdu_isle(pdu)
            except ModbusHata as exc:
                cevap_pdu = bytes([pdu[0] | 0x80, exc.kod])
                log.warning("Exception cevabi: fc=0x%02X kod=%s", pdu[0], exc.kod)
            except Exception:
                log.exception("Beklenmeyen hata")
                cevap_pdu = bytes([pdu[0] | 0x80, 0x04])   # 04 = slave device failure

            cevap = struct.pack(">HHHB", tid, 0, len(cevap_pdu) + 1, uid) + cevap_pdu
            self.request.sendall(cevap)

        log.info("Baglanti kapandi: %s", self.client_address)


class ModbusTcpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


# --------------------------------------------------------------------------
# Fiziksel dunya simulasyonu
# --------------------------------------------------------------------------

def kapak_simulasyonu() -> None:
    """Coil'deki 0->1 gecisini yakalar ve kapak sensorunu oynatir."""
    onceki = [False] * RAF_SAYISI

    def kapagi_kapat(raf_index: int) -> None:
        time.sleep(KAPAK_ACIK_KALMA_SN)
        DEPO.sensor_ayarla(raf_index, False)
        log.info("Raf %s kapagi KAPANDI (simulasyon)", raf_index + 1)

    while True:
        coils = DEPO.coil_oku(0, RAF_SAYISI)
        for i, deger in enumerate(coils):
            if deger and not onceki[i]:
                log.info("Raf %s kilidi ACILDI (coil %s)", i + 1, i)
                DEPO.sensor_ayarla(i, True)
                threading.Thread(target=kapagi_kapat, args=(i,), daemon=True).start()
        onceki = coils
        time.sleep(0.05)


def main() -> None:
    threading.Thread(target=kapak_simulasyonu, daemon=True).start()
    with ModbusTcpServer((HOST, PORT), ModbusTcpHandler) as sunucu:
        log.info("Modbus TCP simulatoru dinliyor: %s:%s (unit id %s)", HOST, PORT, UNIT_ID)
        log.info("Durdurmak icin Ctrl+C")
        try:
            sunucu.serve_forever()
        except KeyboardInterrupt:
            log.info("Kapatiliyor")


if __name__ == "__main__":
    main()
