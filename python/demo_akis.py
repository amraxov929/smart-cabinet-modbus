"""
Uctan uca senaryo: kullanici kamera seciyor -> form dolduruyor ->
kapak aciliyor -> stok dusuyor -> kapak kapaniyor.

Buradaki kritik nokta ATOMIKLIK: veritabanindan stok dusmek ile
fiziksel olarak kapagi acmak iki ayri sistem. Ikisini birden garanti
edemeyiz, bu yuzden "bekleyen islem" (pending) deseni kullaniyoruz:

    1. islem PENDING olarak yazilir (stok henuz dusmez)
    2. kapak acilir
    3. kapak kapandigi dogrulanir
    4. islem TAMAMLANDI'ya cevrilir ve stok dusulur (tek transaction)

Kapak acilmazsa islem IPTAL olur, stok bozulmaz.
Kapak acildiktan sonra kapanisi dogrulanamazsa (kapak acik kaldi, baglanti
koptu, yazilim coktu) urunun alinip alinmadigi bilinemez. Kayit PENDING
kalir ve bir sonraki aciliste "elle sayim gerekli" diye listelenir.

Calistirma (once plc_simulator.py'yi baslat):
    python demo_akis.py
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from modbus_dolap import DolapHatasi, DolapKontrol, KapakAcilmadi, KilitReddedildi

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("demo")

DB_YOLU = Path(__file__).with_name("stok.db")
PLC_HOST = "127.0.0.1"
PLC_PORT = 5020


# --------------------------------------------------------------------------
# Veritabani
# --------------------------------------------------------------------------

SEMA = """
CREATE TABLE IF NOT EXISTS kamera (
    id           INTEGER PRIMARY KEY,
    seri_no      TEXT    NOT NULL UNIQUE,
    model        TEXT    NOT NULL,
    raf_no       INTEGER NOT NULL,
    stok_adedi   INTEGER NOT NULL CHECK (stok_adedi >= 0)
);

CREATE TABLE IF NOT EXISTS zimmet (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kamera_id     INTEGER NOT NULL REFERENCES kamera(id),
    kullanici     TEXT    NOT NULL,
    proje_adi     TEXT    NOT NULL,
    kullanim_amaci TEXT   NOT NULL,
    tahmini_iade  TEXT,
    durum         TEXT    NOT NULL,   -- PENDING | TAMAMLANDI | IPTAL
    olusturma     TEXT    NOT NULL DEFAULT (datetime('now')),
    guncelleme    TEXT
);
"""


def db_hazirla(yol: Path | str = DB_YOLU) -> sqlite3.Connection:
    con = sqlite3.connect(yol)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SEMA)
    con.execute(
        "INSERT OR IGNORE INTO kamera (id, seri_no, model, raf_no, stok_adedi) "
        "VALUES (1, 'CAM-A7-001', 'Sony A7 IV', 3, 2)"
    )
    con.commit()
    return con


# --------------------------------------------------------------------------
# Is akisi
# --------------------------------------------------------------------------

def dogrulanmamis_islemler(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Sonucu bilinmeyen, elle sayim gerektiren islemler."""
    return con.execute(
        "SELECT z.id, z.kullanici, k.model, k.raf_no FROM zimmet z "
        "JOIN kamera k ON k.id = z.kamera_id WHERE z.durum = 'PENDING' ORDER BY z.id"
    ).fetchall()


def kamera_teslim_al(
    con: sqlite3.Connection,
    dolap: DolapKontrol,
    kamera_id: int,
    kullanici: str,
    form: dict[str, str],
) -> int:
    """Kamerayi dolaptan teslim eder. Basarili olursa zimmet id doner."""

    kamera = con.execute(
        "SELECT * FROM kamera WHERE id = ?", (kamera_id,)
    ).fetchone()
    if kamera is None:
        raise ValueError(f"Kamera bulunamadi: {kamera_id}")
    if kamera["stok_adedi"] < 1:
        raise ValueError(f"{kamera['model']} stokta yok")

    # 1) Bekleyen kayit - stok henuz DUSMEZ
    cur = con.execute(
        "INSERT INTO zimmet (kamera_id, kullanici, proje_adi, kullanim_amaci, "
        "tahmini_iade, durum) VALUES (?, ?, ?, ?, ?, 'PENDING')",
        (kamera_id, kullanici, form["proje_adi"], form["kullanim_amaci"],
         form.get("tahmini_iade")),
    )
    zimmet_id = cur.lastrowid
    con.commit()
    log.info("Zimmet #%s PENDING olusturuldu", zimmet_id)

    try:
        # 2-3) Kapagi ac, kullanici alsin, kapandigini dogrula
        with dolap.raf_ac(kamera["raf_no"]):
            log.info("Raf %s acik - kullanici %s urunu aliyor",
                     kamera["raf_no"], kullanici)
    except (KilitReddedildi, KapakAcilmadi) as exc:
        # Kapak hic acilmadi: urun kesinlikle rafta, iptal etmek guvenli.
        con.execute(
            "UPDATE zimmet SET durum = 'IPTAL', guncelleme = datetime('now') "
            "WHERE id = ?", (zimmet_id,)
        )
        con.commit()
        log.error("Zimmet #%s IPTAL edildi: %s", zimmet_id, exc)
        raise
    except DolapHatasi as exc:
        # Kilit surulmus olabilir: urun alindi mi bilinmiyor, PENDING kalir.
        log.error("Zimmet #%s dogrulanamadi, elle sayim gerekli: %s", zimmet_id, exc)
        raise

    # 4) Kapak kapandi -> stok dusumu ve zimmet onayi tek transaction'da
    with con:
        dusum = con.execute(
            "UPDATE kamera SET stok_adedi = stok_adedi - 1 "
            "WHERE id = ? AND stok_adedi > 0", (kamera_id,)
        )
        if dusum.rowcount != 1:
            raise RuntimeError(f"Zimmet #{zimmet_id}: stok dusulemedi, elle sayim gerekli")
        con.execute(
            "UPDATE zimmet SET durum = 'TAMAMLANDI', guncelleme = datetime('now') "
            "WHERE id = ?", (zimmet_id,)
        )
    log.info("Zimmet #%s TAMAMLANDI, stok dusuldu", zimmet_id)
    return zimmet_id


def main() -> None:
    con = db_hazirla()
    for islem in dogrulanmamis_islemler(con):
        log.warning("Zimmet #%s dogrulanmadi (%s, raf %s) - elle sayim gerekli",
                    islem["id"], islem["model"], islem["raf_no"])
    onceki = con.execute("SELECT stok_adedi FROM kamera WHERE id = 1").fetchone()[0]
    log.info("Islem oncesi stok: %s", onceki)

    with DolapKontrol(host=PLC_HOST, port=PLC_PORT, slave_id=1) as dolap:
        log.info("PLC firmware surumu: %s", dolap.firmware_surumu())
        kamera_teslim_al(
            con, dolap,
            kamera_id=1,
            kullanici="demo.kullanici",
            form={
                "proje_adi": "Hat-3 Kalite Kontrol",
                "kullanim_amaci": "Uretim bandinda yuzey kusuru tespiti",
                "tahmini_iade": "2026-08-15",
            },
        )

    sonraki = con.execute("SELECT stok_adedi FROM kamera WHERE id = 1").fetchone()[0]
    log.info("Islem sonrasi stok: %s", sonraki)
    con.close()


if __name__ == "__main__":
    main()
