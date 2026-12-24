"""Simulatoru ayni surecte baslatip istemciyi gercek TCP uzerinden dener.

Calistirma (python/ klasorunde):  python -m unittest discover -s tests -v
"""

import socket
import struct
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plc_simulator as sim
from demo_akis import db_hazirla, dogrulanmamis_islemler, kamera_teslim_al
from modbus_dolap import (
    DI_ACIL_STOP, HR_HEARTBEAT, BaglantiHatasi, DolapKontrol,
    KapakAcilmadi, KapakKapanmadi, KilitReddedildi,
)

RAF = 3
FORM = {"proje_adi": "Test", "kullanim_amaci": "Test"}


class DolapTesti(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        sim.KAPAK_ACIK_KALMA_SN = 0.6
        threading.Thread(target=sim.kapak_simulasyonu, daemon=True).start()
        cls.sunucu = sim.ModbusTcpServer(("127.0.0.1", 0), sim.ModbusTcpHandler)
        cls.port = cls.sunucu.server_address[1]
        threading.Thread(target=cls.sunucu.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.sunucu.shutdown()
        cls.sunucu.server_close()

    def setUp(self):
        sim.DEPO.discrete_inputs[:] = [False] * sim.ADRES_ALANI
        self.con = db_hazirla(":memory:")
        self.addCleanup(self.con.close)
        self.dolap = DolapKontrol(
            "127.0.0.1", self.port, timeout=1, kilit_pulse_sn=0.2,
            kapak_acilma_timeout_sn=1, kapak_kapanma_timeout_sn=2,
        )
        self.dolap.baglan()
        self.addCleanup(self.dolap.kapat)

    def teslim(self):
        return kamera_teslim_al(self.con, self.dolap, 1, "test", FORM)

    def durum(self):
        stok = self.con.execute("SELECT stok_adedi FROM kamera").fetchone()[0]
        return stok, self.con.execute("SELECT durum FROM zimmet").fetchone()[0]

    def test_basarili_teslim_stogu_duser(self):
        self.teslim()
        self.assertEqual(self.durum(), (1, "TAMAMLANDI"))
        self.assertFalse(sim.DEPO.coils[RAF - 1], "role enerjili kalmamali")

    def test_acil_stop_iptal_eder(self):
        sim.DEPO.sensor_ayarla(DI_ACIL_STOP, True)
        with self.assertRaises(KilitReddedildi):
            self.teslim()
        self.assertEqual(self.durum(), (2, "IPTAL"))

    def test_kapak_acilmazsa_iptal(self):
        with mock.patch.object(sim.DEPO, "sensor_ayarla"):
            with self.assertRaises(KapakAcilmadi):
                self.teslim()
        self.assertEqual(self.durum(), (2, "IPTAL"))

    def test_kapak_acik_kalirsa_pending(self):
        asil = sim.DEPO.sensor_ayarla
        with mock.patch.object(sim.DEPO, "sensor_ayarla",
                               side_effect=lambda a, d: asil(a, d) if d else None):
            with self.assertRaises(KapakKapanmadi):
                self.teslim()
        self.assertEqual(self.durum(), (2, "PENDING"))
        self.assertEqual(len(dogrulanmamis_islemler(self.con)), 1)

    def test_kapak_acikken_baglanti_koparsa_pending(self):
        asil = self.dolap._kapak_durumu_bekle

        def bekle(raf_no, hedef, timeout_sn):
            if not hedef:
                raise BaglantiHatasi("koptu")
            asil(raf_no, hedef, timeout_sn)

        with mock.patch.object(self.dolap, "_kapak_durumu_bekle", side_effect=bekle):
            with self.assertRaises(BaglantiHatasi):
                self.teslim()
        self.assertEqual(self.durum(), (2, "PENDING"))
        sim.time.sleep(1)   # simulasyondaki kapak kapansin

    def test_gecersiz_raf(self):
        with self.assertRaises(KilitReddedildi):
            self.dolap.kilit_ac(99)

    def test_heartbeat_ve_firmware(self):
        self.dolap.heartbeat(65537)
        self.assertEqual(sim.DEPO.holding[HR_HEARTBEAT], 1)
        self.assertEqual(self.dolap.firmware_surumu(), 101)

    def test_ham_cerceve_exception_kodlari(self):
        for pdu, beklenen in ((b"\x2b", b"\xab\x01"),
                              (struct.pack(">BHH", 1, 600, 1), b"\x81\x02"),
                              (struct.pack(">BHH", 5, 0, 1), b"\x85\x03")):
            with self.subTest(pdu=pdu), socket.create_connection(
                    ("127.0.0.1", self.port), 2) as s:
                s.sendall(struct.pack(">HHHB", 7, 0, len(pdu) + 1, 1) + pdu)
                self.assertEqual(s.recv(64), struct.pack(">HHHB", 7, 0, 3, 1) + beklenen)


if __name__ == "__main__":
    unittest.main()
