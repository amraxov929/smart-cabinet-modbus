/*
 * Kamera stok dolabi - Modbus TCP kilit kontrol katmani (Java / j2mod).
 *
 * Maven:
 *   <dependency>
 *     <groupId>com.ghgande</groupId>
 *     <artifactId>j2mod</artifactId>
 *     <version>3.2.1</version>
 *   </dependency>
 *
 * Python surumuyle ayni adres haritasini ve ayni akisi uygular.
 */

import com.ghgande.j2mod.modbus.ModbusException;
import com.ghgande.j2mod.modbus.facade.ModbusTCPMaster;
import com.ghgande.j2mod.modbus.util.BitVector;

public class DolapKontrol implements AutoCloseable {

    /** Bir rafin Modbus adres eslemesi. */
    public record RafAdresi(int kilitCoil, int kapakInput) {
        public static RafAdresi of(int rafNo) {
            return new RafAdresi(rafNo - 1, rafNo - 1);
        }
    }

    public static class DolapHatasi extends Exception {
        public DolapHatasi(String mesaj) { super(mesaj); }
        public DolapHatasi(String mesaj, Throwable sebep) { super(mesaj, sebep); }
    }

    public static class KapakAcilmadi extends DolapHatasi {
        public KapakAcilmadi(String mesaj) { super(mesaj); }
    }

    public static class KapakKapanmadi extends DolapHatasi {
        public KapakKapanmadi(String mesaj) { super(mesaj); }
    }

    private static final int DI_ACIL_STOP = 100;
    private static final int HR_HEARTBEAT = 10;

    private final ModbusTCPMaster master;
    private final int slaveId;
    private final long kilitPulseMs;
    private final long kapakAcilmaTimeoutMs;
    private final long kapakKapanmaTimeoutMs;

    public DolapKontrol(String host, int port, int slaveId) throws DolapHatasi {
        this(host, port, slaveId, 400, 8_000, 60_000);
    }

    public DolapKontrol(String host, int port, int slaveId,
                        long kilitPulseMs, long kapakAcilmaTimeoutMs,
                        long kapakKapanmaTimeoutMs) throws DolapHatasi {
        this.slaveId = slaveId;
        this.kilitPulseMs = kilitPulseMs;
        this.kapakAcilmaTimeoutMs = kapakAcilmaTimeoutMs;
        this.kapakKapanmaTimeoutMs = kapakKapanmaTimeoutMs;
        this.master = new ModbusTCPMaster(host, port, 3_000, true);
        try {
            master.connect();
        } catch (Exception exc) {
            throw new DolapHatasi(host + ":" + port + " adresine baglanilamadi", exc);
        }
    }

    // ---- dusuk seviye sarmalayicilar -------------------------------------

    private void coilYaz(int adres, boolean deger) throws DolapHatasi {
        try {
            master.writeCoil(slaveId, adres, deger);
        } catch (ModbusException exc) {
            throw new DolapHatasi("Coil " + adres + " yazilamadi", exc);
        }
    }

    private boolean discreteOku(int adres) throws DolapHatasi {
        try {
            BitVector bits = master.readInputDiscretes(slaveId, adres, 1);
            return bits.getBit(0);
        } catch (ModbusException exc) {
            throw new DolapHatasi("Discrete input " + adres + " okunamadi", exc);
        }
    }

    // ---- is seviyesi -----------------------------------------------------

    public boolean kapakAcikMi(int rafNo) throws DolapHatasi {
        return discreteOku(RafAdresi.of(rafNo).kapakInput());
    }

    public boolean acilStopBasiliMi() throws DolapHatasi {
        return discreteOku(DI_ACIL_STOP);
    }

    /** PLC watchdog'unu besler; arayuzden 1 sn'lik timer ile cagrilmali. */
    public void heartbeat(int sayac) throws DolapHatasi {
        try {
            master.writeSingleRegister(slaveId, HR_HEARTBEAT,
                    new com.ghgande.j2mod.modbus.procimg.SimpleRegister(sayac % 65536));
        } catch (ModbusException exc) {
            throw new DolapHatasi("Heartbeat yazilamadi", exc);
        }
    }

    /** Kilit rolesini darbe seklinde surer (surekli enerji bobini isitir). */
    public void kilitAc(int rafNo) throws DolapHatasi {
        int adres = RafAdresi.of(rafNo).kilitCoil();
        try {
            coilYaz(adres, true);
            uyu(kilitPulseMs);
        } finally {
            // Ilk yazmanin cevabi kaybolsa bile role enerjili kalmasin.
            coilYaz(adres, false);
        }
    }

    private void kapakDurumuBekle(int rafNo, boolean hedef, long timeoutMs)
            throws DolapHatasi {
        long bitis = System.nanoTime() + timeoutMs * 1_000_000L;
        while (System.nanoTime() < bitis) {
            if (kapakAcikMi(rafNo) == hedef) {
                return;
            }
            uyu(200);
        }
        String mesaj = "Raf " + rafNo + " kapagi " + (timeoutMs / 1000) + " sn icinde "
                + (hedef ? "acilmadi" : "kapanmadi");
        throw hedef ? new KapakAcilmadi(mesaj) : new KapakKapanmadi(mesaj);
    }

    /** Blok icinde calistirilacak stok islemi. */
    @FunctionalInterface
    public interface RafAcikIsi {
        void calistir() throws Exception;
    }

    /**
     * Rafi acar, {@code is} calisir, sonra kapagin kapandigi dogrulanir.
     * Python tarafindaki {@code raf_ac} context manager'inin karsiligi.
     */
    public void rafAc(int rafNo, RafAcikIsi is) throws Exception {
        if (acilStopBasiliMi()) {
            throw new DolapHatasi("Acil stop basili, kilit acilamaz");
        }
        if (kapakAcikMi(rafNo)) {
            throw new DolapHatasi("Raf " + rafNo + " kapagi zaten acik - once kapatin");
        }

        kilitAc(rafNo);
        kapakDurumuBekle(rafNo, true, kapakAcilmaTimeoutMs);

        try {
            is.calistir();
        } finally {
            // Hata olsa bile kapagin kapandigini dogrula: dolap acik kalmasin.
            kapakDurumuBekle(rafNo, false, kapakKapanmaTimeoutMs);
        }
    }

    private static void uyu(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException exc) {
            Thread.currentThread().interrupt();
        }
    }

    @Override
    public void close() {
        master.disconnect();
    }

    // ---- ornek kullanim --------------------------------------------------

    public static void main(String[] args) throws Exception {
        try (DolapKontrol dolap = new DolapKontrol("127.0.0.1", 5020, 1)) {
            dolap.rafAc(3, () -> System.out.println("Raf 3 acik - kamera aliniyor"));
            System.out.println("Kapak kapandi, stok dusulebilir");
        }
    }
}
