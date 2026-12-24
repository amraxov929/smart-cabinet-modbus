"""
Kamera stok dolabi - Modbus TCP kilit kontrol katmani.

Bu modul arayuzun (UI) dogrudan Modbus konusmasini engeller.
UI sadece `DolapKontrol.raf_ac(raf_no)` cagirir; kilit rolesi, kapak
sensoru, timeout ve hata yonetimi burada kapsullenir.

pymodbus 3.14 API'si kullanilir. DIKKAT: pymodbus 3.10 ve oncesinde
cihaz numarasi parametresi `slave=`, 3.11+ surumlerinde `device_id=`.
Farkli bir surume gecerseniz `_ID` sabitini degistirmek yeterli.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

log = logging.getLogger(__name__)

# Cihaz numarasi parametresinin adi: pymodbus 3.11+ -> "device_id", oncesi -> "slave"
_ID = "device_id"


# --------------------------------------------------------------------------
# Hatalar
# --------------------------------------------------------------------------

class DolapHatasi(Exception):
    """Dolap katmanindaki tum hatalarin ortak atasi."""


class BaglantiHatasi(DolapHatasi):
    """PLC/PCB'ye Modbus TCP baglantisi kurulamadi veya koptu."""


class KilitReddedildi(DolapHatasi):
    """On kosul saglanmadi; kilit rolesi hic surulmedi."""


class KapakAcilmadi(DolapHatasi):
    """Kilit rolesi surulmesine ragmen kapak sensoru 'acik' gormedi."""


class KapakKapanmadi(DolapHatasi):
    """Kullanici kapagi sureti icinde kapatmadi."""


# --------------------------------------------------------------------------
# Adres haritasi
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RafAdresi:
    """Bir rafin Modbus adres eslemesi.

    kilit_coil  : FC05 ile yazilan role cikisi (1 = kilit ac)
    kapak_input : FC02 ile okunan kapak sensoru (1 = kapak acik)
    """
    kilit_coil: int
    kapak_input: int


def varsayilan_harita(raf_sayisi: int = 16) -> dict[int, RafAdresi]:
    """Raf no (1..N) -> Modbus adresi. Donanim degisirse sadece burasi degisir."""
    return {
        raf_no: RafAdresi(kilit_coil=raf_no - 1, kapak_input=raf_no - 1)
        for raf_no in range(1, raf_sayisi + 1)
    }


# Raf disi ortak adresler
COIL_BUZZER = 100
COIL_AYDINLATMA = 101
DI_ACIL_STOP = 100
HR_HEARTBEAT = 10          # PC her saniye artirir, PLC gormezse kilitleri kapatir
IR_FIRMWARE_SURUM = 0
IR_SON_HATA_KODU = 2


# --------------------------------------------------------------------------
# Ana kontrol sinifi
# --------------------------------------------------------------------------

class DolapKontrol:
    """Modbus TCP uzerinden kamera dolabinin kilit/sensor kontrolu."""

    def __init__(
        self,
        host: str,
        port: int = 502,
        slave_id: int = 1,
        timeout: float = 3.0,
        raf_sayisi: int = 16,
        kilit_pulse_sn: float = 0.4,
        kapak_acilma_timeout_sn: float = 8.0,
        kapak_kapanma_timeout_sn: float = 60.0,
    ) -> None:
        self.host = host
        self.port = port
        self.slave_id = slave_id
        self.kilit_pulse_sn = kilit_pulse_sn
        self.kapak_acilma_timeout_sn = kapak_acilma_timeout_sn
        self.kapak_kapanma_timeout_sn = kapak_kapanma_timeout_sn
        self.harita = varsayilan_harita(raf_sayisi)
        self._client = ModbusTcpClient(host=host, port=port, timeout=timeout)

    # ---- baglanti yonetimi ------------------------------------------------

    def baglan(self) -> None:
        if not self._client.connect():
            raise BaglantiHatasi(f"{self.host}:{self.port} adresine baglanilamadi")
        log.info("Dolap PLC baglantisi kuruldu: %s:%s", self.host, self.port)

    def kapat(self) -> None:
        self._client.close()

    def __enter__(self) -> "DolapKontrol":
        self.baglan()
        return self

    def __exit__(self, *_exc) -> None:
        self.kapat()

    # ---- dusuk seviye Modbus sarmalayicilari ------------------------------

    def _coil_yaz(self, adres: int, deger: bool) -> None:
        try:
            cevap = self._client.write_coil(adres, deger, **{_ID: self.slave_id})
        except ModbusException as exc:
            raise BaglantiHatasi(f"Coil {adres} yazilamadi: {exc}") from exc
        if cevap.isError():
            raise BaglantiHatasi(f"Coil {adres} yazma hatasi: {cevap}")

    def _discrete_oku(self, adres: int) -> bool:
        try:
            cevap = self._client.read_discrete_inputs(adres, count=1, **{_ID: self.slave_id})
        except ModbusException as exc:
            raise BaglantiHatasi(f"Discrete input {adres} okunamadi: {exc}") from exc
        if cevap.isError():
            raise BaglantiHatasi(f"Discrete input {adres} okuma hatasi: {cevap}")
        return bool(cevap.bits[0])

    def _holding_yaz(self, adres: int, deger: int) -> None:
        try:
            cevap = self._client.write_register(adres, deger, **{_ID: self.slave_id})
        except ModbusException as exc:
            raise BaglantiHatasi(f"Holding register {adres} yazilamadi: {exc}") from exc
        if cevap.isError():
            raise BaglantiHatasi(f"Holding register {adres} yazma hatasi: {cevap}")

    def _input_reg_oku(self, adres: int) -> int:
        try:
            cevap = self._client.read_input_registers(adres, count=1, **{_ID: self.slave_id})
        except ModbusException as exc:
            raise BaglantiHatasi(f"Input register {adres} okunamadi: {exc}") from exc
        if cevap.isError():
            raise BaglantiHatasi(f"Input register {adres} okuma hatasi: {cevap}")
        return cevap.registers[0]

    # ---- is seviyesi islemler ---------------------------------------------

    def _raf(self, raf_no: int) -> RafAdresi:
        try:
            return self.harita[raf_no]
        except KeyError:
            raise KilitReddedildi(f"Gecersiz raf numarasi: {raf_no}") from None

    def kapak_acik_mi(self, raf_no: int) -> bool:
        return self._discrete_oku(self._raf(raf_no).kapak_input)

    def acil_stop_basili_mi(self) -> bool:
        return self._discrete_oku(DI_ACIL_STOP)

    def firmware_surumu(self) -> int:
        return self._input_reg_oku(IR_FIRMWARE_SURUM)

    def heartbeat(self, sayac: int) -> None:
        """PLC watchdog'unu besler. Arayuzden 1 sn'lik timer ile cagrilmali."""
        self._holding_yaz(HR_HEARTBEAT, sayac % 65536)

    def kilit_ac(self, raf_no: int) -> None:
        """Kilit rolesini darbe (pulse) seklinde surer.

        Elektromanyetik kilitler surekli enerjide isinir; bu yuzden coil'i
        acik birakmak yerine kisa sure surup birakiyoruz.
        """
        adres = self._raf(raf_no).kilit_coil
        try:
            self._coil_yaz(adres, True)
            time.sleep(self.kilit_pulse_sn)
        finally:
            # Ilk yazmanin cevabi kaybolsa bile role enerjili kalmasin.
            self._coil_yaz(adres, False)
        log.info("Raf %s kilit darbesi verildi (coil %s)", raf_no, adres)

    def _kapak_durumu_bekle(self, raf_no: int, hedef: bool, timeout_sn: float) -> None:
        """Kapak sensoru `hedef` degerine gelene kadar bekler."""
        bitis = time.monotonic() + timeout_sn
        while time.monotonic() < bitis:
            if self.kapak_acik_mi(raf_no) is hedef:
                return
            time.sleep(0.2)
        durum = "acilmadi" if hedef else "kapanmadi"
        raise (KapakAcilmadi if hedef else KapakKapanmadi)(
            f"Raf {raf_no} kapagi {timeout_sn:.0f} sn icinde {durum}"
        )

    # ---- ana akis ---------------------------------------------------------

    @contextmanager
    def raf_ac(self, raf_no: int):
        """Rafi acar, blok icinde stok islemini yapmani bekler, kapanisi dogrular.

        Kullanim:
            with dolap.raf_ac(3):
                envanter.stok_dus(kamera_id, kullanici, proje)

        Blok icinde hata olursa kapak yine de kapatilmayi bekler; stok
        dusumu commit EDILMEZ (cagiran taraf transaction'i geri alir).
        """
        if self.acil_stop_basili_mi():
            raise KilitReddedildi("Acil stop basili, kilit acilamaz")

        if self.kapak_acik_mi(raf_no):
            raise KilitReddedildi(f"Raf {raf_no} kapagi zaten acik - once kapatin")

        self.kilit_ac(raf_no)
        self._kapak_durumu_bekle(raf_no, hedef=True, timeout_sn=self.kapak_acilma_timeout_sn)
        log.info("Raf %s acildi, kullanici urunu aliyor", raf_no)

        try:
            yield
        finally:
            # Kullanici kapagi kapatana kadar bekle. Hata firlatsa bile
            # bu bekleme calisir; boylece dolap "acik unutulmus" kalmaz.
            self._kapak_durumu_bekle(
                raf_no, hedef=False, timeout_sn=self.kapak_kapanma_timeout_sn
            )
            log.info("Raf %s kapagi kapandi", raf_no)
