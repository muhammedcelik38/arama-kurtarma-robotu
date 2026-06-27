import socket
import lgpio
import time
import threading
import io
from picamera2 import Picamera2
from picamera2.encoders import MJPEGEncoder
from picamera2.outputs import FileOutput


# Raspberry Pi uzerindeki GPIO pinlerini kontrol etmek icin
# kullanilan "lgpio" kutuphanesinin baglantisini aciyoruz.
CHIP = 0
h = lgpio.gpiochip_open(CHIP)  # 0 numarali GPIO cipini ac 

# --- Pin Tanimlamalari ---
far = 4  # Far pini

# Sol Motor Sürücü
m1_rpwm = 17  # Sol motor RPWM
m1_lpwm = 27  # Sol motor LPWM
m1_en   = 22  # Sol motor enable

# Sağ Motor Sürücü
m2_rpwm = 23  # Motor 2 - saga/ileri donus PWM pini
m2_lpwm = 24  # Motor 2 - sola/geri donus PWM pini
m2_en   = 25  # Motor 2 - enable (etkinlestirme) pini

# Mesafe sensoru pinleri
TRIG_ON   = 5   # On sensor
ECHO_ON   = 6   # On sensor
TRIG_ARKA = 12  # Arka sensor
ECHO_ARKA = 13  # Arka sensor

# Cikis olarak kullanilacak tum pinleri ayarladık
for pin in [far, m1_rpwm, m1_lpwm, m1_en, m2_rpwm, m2_lpwm, m2_en, TRIG_ON, TRIG_ARKA]:
    lgpio.gpio_claim_output(h, pin)

# Echo pinleri sinyal okuyacagi icin giris olarak ayarladık
lgpio.gpio_claim_input(h, ECHO_ON)
lgpio.gpio_claim_input(h, ECHO_ARKA)

# Baslangic durumlari: motorlari etkinlestir, fari ve tetikleyicileri kapali/sifir yap
lgpio.gpio_write(h, m1_en, 1)      # Sol motor surucusunu etkinlestir
lgpio.gpio_write(h, m2_en, 1)      # Sağ motor surucusunu etkinlestir
lgpio.gpio_write(h, far, 0)        # Far baslangicta kapali
lgpio.gpio_write(h, TRIG_ON, 0)    # On sensor tetikleyicisini sifirla
lgpio.gpio_write(h, TRIG_ARKA, 0)  # Arka sensor tetikleyicisini sifirla


# Kamera kodları
class StreamOutput(io.BufferedIOBase):
    """
    Picamera2'nin urettigi her bir JPEG kareyi (frame) bellekte tutan
    ve yeni kare geldiginde bekleyen thread'lere haber veren ozel cikis sinifi.
    """
    def __init__(self):
        self.frame = None                 # En son yakalanan JPEG kare (byte verisi)
        self.lock = threading.Condition()  # Frame guncellendiginde diger thread'leri uyandirmak icin

    def write(self, buf):
        # Encoder her yeni kare urettiginde bu fonksiyon cagrilir
        with self.lock:
            self.frame = buf        # Yeni kareyi sakla
            self.lock.notify_all()  # Kareyi bekleyen tum thread'leri uyandir (orn. /stream isteyen istemciler)

stream_output = StreamOutput()

# Kamerayi baslat ve video modunda 640x480 cozunurlukte yapilandir
picam2 = Picamera2()
config = picam2.create_video_configuration(main={"size": (640, 480)})
picam2.configure(config)
# MJPEG formatinda surekli kayit baslat; her kare stream_output'a yazilacak
picam2.start_recording(MJPEGEncoder(), FileOutput(stream_output))

# Sensörler
mesafe_on   = -1.0  # On sensorden okunan en son mesafe (cm).
mesafe_arka = -1.0  # Arka sensorden okunan en son mesafe (cm)
sensor_lock = threading.Lock()  # mesafe_on / mesafe_arka degiskenlerine guvenli (thread-safe) erisim icin kilit

def tek_olcum(trig, echo):
    """
    Tek bir ultrasonik mesafe olcumu yapar (HC-SR04 mantigi).
    1) TRIG pinine kisa bir yuksek (HIGH) atis gonderilir (10 mikrosaniye)
    2) ECHO pini yuksek olana kadar beklenir (sesin gonderildigi an)
    3) ECHO pini tekrar dusuk olana kadar (sesin geri dondugu an) gecen sure olculur
    4) Bu sureden, ses hizi kullanilarak mesafe (cm) hesaplanir

    Donus degeri:
    - Gecerli bir sayi (cm)  -> basarili olcum
    - None                   -> echo sinyali hic gelmedi / zaman asimi (gercek hata, kablo/sensor sorunu olabilir)
    - "YAKIN"                -> echo cok kisa surdu, yani engel sensorun olcebildigi en yakin mesafenin
                                  altinda (~2cm). Bu bir sensor arizasi DEGIL, engelin gercekten cok
                                  yakinda oldugunun isaretidir.
    """
    lgpio.gpio_write(h, trig, 0)
    time.sleep(0.002)
    lgpio.gpio_write(h, trig, 1)   # Tetikleme sinyalini gonder (10 mikrosaniyelik darbe)
    time.sleep(0.00001)
    lgpio.gpio_write(h, trig, 0)

    # ECHO pini HIGH olana kadar bekle (ses dalgasinin gonderilmeye baslandigi an).
    # Not: timeout 40ms -> 60ms'ye cikarildi; bazi modullerde tetikleme ile echo baslangici
    # arasinda beklenenden biraz daha uzun surebiliyor, bu da gercek olcumleri bosuna eliyordu.
    t0 = time.time()
    while lgpio.gpio_read(h, echo) == 0:
        if time.time() - t0 > 0.06:  # 60ms icinde sinyal gelmezse zaman asimi -> sensor cevap vermiyor (gercek hata)
            return None
    start = time.time()

    # ECHO pini LOW olana kadar bekle (sesin geri yansiyip alindigi an)
    while lgpio.gpio_read(h, echo) == 1:
        if time.time() - start > 0.06:  # 60ms'den uzun surerse zaman asimi -> menzil disi/hata (gercek hata)
            return None
    stop = time.time()

    # Mesafe hesabi: (gecen sure * ses hizi(cm/s)) / 2  -> 2'ye bolunur cunku ses gidis-donus yapar
    m = round((stop - start) * 34300 / 2, 1)

    if m > 400:  # 400cm uzerindeki sonuclar gercekten guvenilmez (sensorun menzili disinda)
        return None
    if m < 2:
        # HC-SR04 sensorler ~2cm altinda dogru olcum yapamaz (echo darbesi sensorun kendi
        # titresimiyle / "ring" etkisiyle karisir). Ama bu, "engel yok / sensor bozuk" anlamina
        # gelmez; tam tersi, engel sensorun olcebildigi en yakin noktadan da yakindir.
        return "YAKIN"
    return m

def medyan_olcum(trig, echo):
    """
    Tek olcumler gurultulu/hatali olabileceginden, 5 olcum alip
    bunlarin medyanini (ortanca degerini) dondurur. Bu sayede ani
    hatali okumalar (aykiri degerler) sonucu bozmaz.

    Donus degeri:
    - Gecerli bir sayi (cm) -> basarili olcum
    - -1.0  -> gercek sensor hatasi (hic echo alinamadi, kablo/baglanti sorunu olabilir)
    - -2.0  -> engel cok yakin (sensorun olcebildigi en yakin mesafenin altinda, ~2cm)
    """
    olcumler = []
    yakin_sayisi = 0
    for _ in range(5):
        m = tek_olcum(trig, echo)
        if m == "YAKIN":
            yakin_sayisi += 1
        elif m is not None:
            olcumler.append(m)
        time.sleep(0.06)  # Sensorlerin birbirine karismamasi (capraz yanki) icin olcumler arasi bekleme

    # 5 olcumden en az 2'si "cok yakin" donduyse, bu artik gurultu degil, gercekten
    # engelin sensorun olcebildigi en yakin noktadan da yakin oldugunu gosterir.
    if yakin_sayisi >= 2:
        return -2.0

    if not olcumler:
        return -1.0  # Hic gecerli olcum yok -> gercek sensor hatasi

    olcumler.sort()
    return olcumler[len(olcumler) // 2]  # Siralanmis listenin ortanca elemani = medyan


def sensor_loop():
    """
    Arka planda surekli calisan dongu: on ve arka sensorlerden
    sirayla medyan mesafe olcumu alir ve global degiskenleri gunceller.
    Bu fonksiyon ayri bir thread icinde calisir, boylece sensor okuma
    islemi web sunucusunu / motor kontrolunu bloklamaz.
    """
    global mesafe_on, mesafe_arka
    while True:
        on   = medyan_olcum(TRIG_ON,   ECHO_ON)
        arka = medyan_olcum(TRIG_ARKA, ECHO_ARKA)
        with sensor_lock:  # Degiskenleri guncellerken diger thread'lerin yari-guncel veri okumasini onle
            mesafe_on   = on
            mesafe_arka = arka

# Sensor okuma donguyu arka planda (daemon) bir thread olarak baslat.
# daemon=True -> ana program kapaninca bu thread de otomatik sonlanir.
t_sensor = threading.Thread(target=sensor_loop, daemon=True)
t_sensor.start()

# MOTORLAR (Hareket kontrol fonksiyonlari - PWM hiz kontrollu)
# %0 durumunda = motor durur, %100 durumunda = motor tam hizda doner.

PWM_FREKANS = 1000  # PWM frekansi 


MIN_DUTY = 35


motor_hiz = 60
hiz_lock = threading.Lock()  # motor_hiz degiskenine guvenli (thread-safe) erisim icin kilit

def hiz_ayarla(yeni_hiz):
    """
    Web arayuzundeki kaydirici (slider) ile gelen hiz yuzdesini (0-100) gecerli
    araliga sikistirip global motor_hiz degiskenini gunceller. Bu fonksiyon
    sadece HIZI degistirir, motoru hareket ettirmez (yon komutlari ayrica gelir).
    """
    global motor_hiz
    try:
        v = int(float(yeni_hiz))
    except (TypeError, ValueError):
        return
    v = max(0, min(100, v))  # 0-100 araligina sıkıştir (gecersiz/asiri degerlere karsi guvenlik)
    with hiz_lock:
        motor_hiz = v

def _guncel_hiz():
    """Su anki hiz yuzdesini thread-safe sekilde okur."""
    with hiz_lock:
        return motor_hiz

def _pwm_duty(hiz_yuzde):
    """
    Slider'dan gelen kullanici hizini (0-100) motorun GERCEKTE calisabildigi
    duty cycle araligina (MIN_DUTY-100) esler. Boylece kullanici "dusuk hiz"
    secse de motor, donemeyecegi kadar zayif bir sinyal almaz.

    0  -> 0       (tam durma, motor hic calismiyor)
    1  -> MIN_DUTY (en dusuk ama hala donebilen hiz)
    100 -> 100    (tam hiz)
    Aradaki degerler MIN_DUTY ile 100 arasinda dogrusal olarak olceklenir.
    """
    if hiz_yuzde <= 0:
        return 0
    # 1-100 araligini MIN_DUTY-100 araligina dogrusal esleme
    return round(MIN_DUTY + (hiz_yuzde / 100) * (100 - MIN_DUTY))

# Motor komutlarini thread-safe sekilde sirayla calistirmak icin kilit.
# Bircok hizli tus basiminda komutlar birbirine karismasin diye.
motor_lock = threading.Lock()

def _motor_reset():
    """Tum motor PWM cikislarini sifirla - her komut oncesi cagrilan ic fonksiyon.
    tx_pwm ile baslatilan bir PWM sinyali yalnizca tx_pwm(..., 0) ile durdurulabilir;
    gpio_write(pin, 0) tx_pwm'i durdurmaz. Bu yuzden her pin tx_pwm ile sifirlanir."""
    lgpio.tx_pwm(h, m1_rpwm, PWM_FREKANS, 0)
    lgpio.tx_pwm(h, m1_lpwm, PWM_FREKANS, 0)
    lgpio.tx_pwm(h, m2_rpwm, PWM_FREKANS, 0)
    lgpio.tx_pwm(h, m2_lpwm, PWM_FREKANS, 0)

def ileri():
    """Her iki motoru da ileri yonde, secili hizla calistirarak robotu duz ileri hareket ettirir."""
    with motor_lock:
        duty = _pwm_duty(_guncel_hiz())
        _motor_reset()  # Once tum pinleri temizle, sonra yeni komut uygula
        lgpio.tx_pwm(h, m1_rpwm, PWM_FREKANS, duty)
        lgpio.tx_pwm(h, m2_lpwm, PWM_FREKANS, duty)

def geri():
    """Her iki motoru da geri yonde, secili hizla calistirarak robotu duz geri hareket ettirir."""
    with motor_lock:
        duty = _pwm_duty(_guncel_hiz())
        _motor_reset()
        lgpio.tx_pwm(h, m1_lpwm, PWM_FREKANS, duty)
        lgpio.tx_pwm(h, m2_rpwm, PWM_FREKANS, duty)

def sag():
    """Sadece m1 motoru ileri calistirarak robotu saga dondurur (m2 durur)."""
    with motor_lock:
        duty = _pwm_duty(_guncel_hiz())
        _motor_reset()
        lgpio.tx_pwm(h, m1_rpwm, PWM_FREKANS, duty)

def sol():
    """Sadece m2 motoru ileri calistirarak robotu sola dondurur (m1 durur)."""
    with motor_lock:
        duty = _pwm_duty(_guncel_hiz())
        _motor_reset()
        lgpio.tx_pwm(h, m2_lpwm, PWM_FREKANS, duty)

def dur():
    """Tum motor pinlerinde PWM cikisini sifirlayarak robotu tamamen durdurur."""
    with motor_lock:
        _motor_reset()

def far_ac():
    """Far (on isik) pinini HIGH yaparak fari acar."""
    lgpio.gpio_write(h, far, 1)

def far_kapat():
    """Far (on isik) pinini LOW yaparak fari kapatir."""
    lgpio.gpio_write(h, far, 0)

dur()  # Program baslarken motorlarin kesin olarak durdurulmus halde oldugundan emin ol

#Sunucu başlama
def open_socket():
    """
    80 numarali portta (standart HTTP portu) dinleme yapan bir TCP soketi acar.
    Bu soket, tarayicidan gelen HTTP isteklerini karsilamak icin kullanilir.
    """
    address = ('0.0.0.0', 80)  # Tum ag arayuzlerinden 80 portuna gelen baglantilari kabul et
    connection = socket.socket()
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # Sunucu yeniden baslatildiginda "adres kullanimda" hatasini onler
    connection.bind(address)
    connection.listen(10)  # Ayni anda en fazla 10 baglantiyi kuyrukta tutabilir
    print("Sunucu baslatildi.")
    return connection

# ============================================================
# MJPEG STREAM (Kameradan tarayiciya canli goruntu akisi)
# ============================================================
def send_stream(client):
    """
    Tarayiciya surekli JPEG kareleri gondererek "multipart/x-mixed-replace"
    formatinda canli video akisi (MJPEG stream) saglar.
    Bu fonksiyon sonsuz dongude calisir; baglanti kesilene kadar
    her yeni kare geldiginde istemciye gonderilir.
    """
    try:
        # MJPEG stream'i icin ozel HTTP basligi: tarayici bunu ardisik resimler dizisi olarak yorumlar
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n"
        )
        client.send(header.encode())
        while True:
            with stream_output.lock:
                stream_output.lock.wait()       # Yeni bir kare gelene kadar bekle (write() icindeki notify_all ile uyanir)
                frame = stream_output.frame      # En guncel kareyi al
            if frame is None:
                continue
            # Her kareyi "--frame" sinirlayicisi ile ayrilmis bir parca olarak gonder
            part = (
                "--frame\r\n"
                "Content-Type: image/jpeg\r\n"
                f"Content-Length: {len(frame)}\r\n\r\n"
            )
            client.send(part.encode() + frame + b"\r\n")
    except Exception:
        # Tarayici sayfayi kapattiginda / baglanti kesildiginde olusan hatayi sessizce yut
        pass
    finally:
        client.close()  # Baglantiyi her durumda duzgunce kapat

# ============================================================
# HTML (Web arayuzu - kontrol paneli sayfasi)
# ============================================================
def webpage():
    """
    Robotun kontrol panelini (kamera goruntusu + yon tuslari + far tuslari
    + sensor durum kutulari) iceren HTML sayfasini dondurur.
    Duzen: Kamera goruntusu SOLDA, kontrol tuslari SAGDA (flexbox ile).
    """
    html = """<!DOCTYPE html>
<html>
<head>
    <title>Robot Control</title>
    <style>
        body { font-family: Arial, sans-serif; background: #1a1a2e; color: white; text-align: center; padding: 8px; }

        /* Sensor durum kutulari ustte ortalanmis sekilde durur */
        .sensor-row { margin-bottom: 6px; }
        .sensor-box {
            border-radius: 12px;
            padding: 10px 20px;
            display: inline-block;
            margin: 5px;
            font-size: 16px;
            font-weight: bold;
            min-width: 200px;
            transition: background 0.3s;
        }
        .sensor-label { font-size: 11px; opacity: 0.75; margin-bottom: 1px; }

        /* Ana icerik alani: kamera solda, tuslar sagda yan yana */
        .main-area {
            display: flex;
            flex-wrap: nowrap;
            justify-content: center;
            align-items: flex-start;
            gap: 16px;
            max-width: 1100px;
            margin: 0 auto;
        }

        .kamera-alani { flex: 1 1 auto; min-width: 0; }
        #kamera {
            width: 700px;
            max-width: 100%;
            border-radius: 14px;
            margin: 0 auto;
            display: block;
            border: 3px solid #0f3460;
        }

        /* Kontrol tuslari alani: kameranin saginda */
        .kontrol-alani {
            flex: 0 0 340px;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: flex-start;
        }

        .dpad {
            display: grid;
            grid-template-columns: 105px 105px 105px;
            grid-template-rows: 105px 105px 105px;
            gap: 8px;
        }

        .btn {
            height: 105px; width: 105px;
            font-size: 17px; font-weight: bold;
            border: none; border-radius: 16px;
            background: #16213e; color: white;
            cursor: pointer; margin: 0;
            display: flex; align-items: center; justify-content: center;
            flex-direction: column;
            user-select: none;
            -webkit-user-select: none;
        }
        .btn:hover { background: #0f3460; }
        .btn:active { background: #1a5276; transform: scale(0.96); }
        .btn-stop { background: #e74c3c; }
        .btn-stop:hover { background: #c0392b; }
        .btn-stop:active { background: #a93226; }
        .btn-far { background: #f1c40f; color: #333; height: 62px; width: 145px; font-size: 16px; }
        .btn-far-off { background: #2c2c2c; height: 62px; width: 145px; font-size: 16px; }
        .btn-far:active { transform: scale(0.96); }
        .btn-far-off:active { transform: scale(0.96); }

        .far-row { margin-top: 10px; display: flex; gap: 10px; }

        /* Hiz kaydiricisi alani */
        .hiz-alani {
            margin-top: 10px;
            width: 100%;
            max-width: 280px;
            background: #16213e;
            border-radius: 12px;
            padding: 8px 14px;
        }
        .hiz-baslik {
            display: flex;
            justify-content: space-between;
            font-size: 12px;
            margin-bottom: 6px;
            opacity: 0.85;
        }
        #hiz-deger { font-weight: bold; color: #2ecc71; }
        #hiz-slider {
            width: 100%;
            height: 7px;
            accent-color: #2ecc71;
            cursor: pointer;
        }

        /* Aktif komut gostergesi */
        #komut-durum {
            margin-top: 10px;
            font-size: 13px;
            opacity: 0.6;
            height: 18px;
        }
    </style>
</head>
<body>
    <!-- Ust kisim: sensor mesafe bilgileri -->
    <div class="sensor-row">
        <div class="sensor-label">On Sensor</div>
        <div id="box-on" class="sensor-box" style="background:#888">Baglaniyor...</div>
        <div class="sensor-label">Arka Sensor</div>
        <div id="box-arka" class="sensor-box" style="background:#888">Baglaniyor...</div>
    </div>

    <!-- Ana alan: SOLDA kamera, SAGDA tuslar -->
    <div class="main-area">
        <div class="kamera-alani">
            <img id="kamera" src="/stream" alt="Kamera">
        </div>

        <div class="kontrol-alani">
            <div class="dpad">
                <div></div>
                <button class="btn" onclick="komut('mileri')">&#9650;<br>Ileri</button>
                <div></div>

                <button class="btn" onclick="komut('msol')">&#9668;<br>Sol</button>
                <button class="btn btn-stop" onclick="komut('mdur')">DUR</button>
                <button class="btn" onclick="komut('msag')">&#9658;<br>Sag</button>

                <div></div>
                <button class="btn" onclick="komut('mgeri')">&#9660;<br>Geri</button>
                <div></div>
            </div>

            <div id="komut-durum"></div>

            <div class="hiz-alani">
                <div class="hiz-baslik">
                    <span>Motor Hizi</span>
                    <span id="hiz-deger">__HIZ__%</span>
                </div>
                <input type="range" id="hiz-slider" min="0" max="100" value="__HIZ__">
            </div>

            <div class="far-row">
                <button class="btn btn-far" onclick="komut('far_ac')">Far Ac</button>
                <button class="btn btn-far-off" onclick="komut('far_kapat')">Far Kapat</button>
            </div>
        </div>
    </div>

    <script>
        // Komut gondermek icin AJAX kullaniyor; sayfa yenilenmiyor.
        // Bu sayede tuslara art arda basildiginda yonler karismiyor.
        function komut(yol) {
            fetch('/' + yol)
                .then(r => r.text())
                .then(() => {
                    document.getElementById('komut-durum').textContent = yol.toUpperCase() + ' gonderildi';
                    setTimeout(() => { document.getElementById('komut-durum').textContent = ''; }, 800);
                })
                .catch(() => {});
        }

        // Mesafe degerine gore sensor kutusunun rengini ve metnini gunceller.
        function renkle(kutu, m) {
            if (m === -2) {
                kutu.style.background = '#e74c3c';
                kutu.innerHTML = '! ENGEL COK YAKIN';
            } else if (m < 0) {
                kutu.style.background = '#888';
                kutu.innerHTML = '? Sensor hatasi';
            } else if (m < 20) {
                kutu.style.background = '#e74c3c';
                kutu.innerHTML = '! ENGEL VAR: ' + m + ' cm';
            } else if (m < 50) {
                kutu.style.background = '#f39c12';
                kutu.innerHTML = '~ Yakin: ' + m + ' cm';
            } else {
                kutu.style.background = '#2ecc71';
                kutu.innerHTML = 'OK Temiz: ' + m + ' cm';
            }
        }

        function guncelle() {
            fetch('/mesafe')
                .then(r => r.text())
                .then(data => {
                    var p = data.split(',');
                    renkle(document.getElementById('box-on'),   parseFloat(p[0]));
                    renkle(document.getElementById('box-arka'), parseFloat(p[1]));
                })
                .catch(() => {});
        }
        setInterval(guncelle, 800);
        guncelle();

        // Hiz kaydirici - debounce ile sunucuya gonder
        var hizSlider = document.getElementById('hiz-slider');
        var hizDeger  = document.getElementById('hiz-deger');
        var hizTimer  = null;

        hizSlider.addEventListener('input', function() {
            hizDeger.textContent = hizSlider.value + '%';
            clearTimeout(hizTimer);
            hizTimer = setTimeout(function() {
                fetch('/hiz?deger=' + hizSlider.value).catch(() => {});
            }, 150);
        });

        // Klavye ile de kontrol: W/yukari=ileri, S/asagi=geri, A/sol=sol, D/sag=sag, Bosluk=dur
        var klavyeBasili = {};
        document.addEventListener('keydown', function(e) {
            if (klavyeBasili[e.key]) return;  // Tus basili tutulunca tekrar tetiklenmesin
            klavyeBasili[e.key] = true;
            if      (e.key === 'ArrowUp'    || e.key === 'w') komut('mileri');
            else if (e.key === 'ArrowDown'  || e.key === 's') komut('mgeri');
            else if (e.key === 'ArrowLeft'  || e.key === 'a') komut('msol');
            else if (e.key === 'ArrowRight' || e.key === 'd') komut('msag');
            else if (e.key === ' ')                            komut('mdur');
        });
        document.addEventListener('keyup', function(e) {
            klavyeBasili[e.key] = false;
            // Ok/WASD tus birakinca otomatik dur
            if (['ArrowUp','ArrowDown','ArrowLeft','ArrowRight','w','s','a','d'].includes(e.key)) {
                komut('stop');
            }
        });
    </script>
</body>
</html>"""
    # Slider'in baslangic degerini, sunucudaki guncel motor_hiz degeriyle degistir.
    # Boylece sayfa her yenilendiginde slider, motorun o anki gercek hiz ayarini gosterir.
    html = html.replace('__HIZ__', str(_guncel_hiz()))
    return html

# ============================================================
# SUNUCU (Gelen HTTP isteklerini isleme)
# ============================================================
def handle_client(client):
    """
    Bir tarayicidan/istemciden gelen tek bir baglantiyi isler:
    - Istenen yol (path) /stream ise canli kamera akisi baslatilir
    - /mesafe ise en guncel sensor verileri duz metin olarak dondurulur
    - /hiz?deger=NN ise motor hizi (yuzde) guncellenir
    - /forward, /left, /stop, /right, /back gibi yollar motor komutlarini tetikler
    - /far_ac, /far_kapat far'i acar/kapatir
    - Her durumda (komut calistiktan sonra) guncel HTML kontrol sayfasi gonderilir
    """
    try:
        request = client.recv(1024)
        request = str(request)

        try:
            path = request.split()[1]  # HTTP isteginin ikinci kelimesi = istenen yol (orn. "/forward")
        except IndexError:
            client.close()
            return

        if path == '/stream':
            send_stream(client)  # Kamera akisi kendi sonsuz dongusunde yonetilir, burada fonksiyon biter
            return

        if path == '/mesafe':
            # Sensor verisini "on,arka" formatinda duz metin olarak gonder (JS tarafindan okunur)
            with sensor_lock:
                on   = mesafe_on
                arka = mesafe_arka
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n" + str(on) + ',' + str(arka)
            client.send(response.encode())
            client.close()
            return

        if path.startswith('/hiz'):
            # Hiz kaydiricisindan gelen istek "/hiz?deger=NN" formatindadir.
            # Sayfa yeniden yuklenmesin diye sadece kisa bir metin cevabi donulur.
            try:
                deger = path.split('deger=')[1]
            except IndexError:
                deger = None
            if deger is not None:
                hiz_ayarla(deger)
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n" + str(_guncel_hiz())
            client.send(response.encode())
            client.close()
            return

        # Yon ve far komutlarini ilgili fonksiyonlara yonlendir
        if path == '/mileri':
            ileri()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/msol':
            sol()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/mdur':
            dur()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/msag':
            sag()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/mgeri':
            geri()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/far_ac':
            far_ac()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        elif path == '/far_kapat':
            far_kapat()
            response = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nOK"
            client.send(response.encode())
        else:
            # Ana sayfa (/ veya bilinmeyen yollar): HTML kontrol panelini gonder
            html = webpage()
            http_response = "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html
            client.sendall(http_response.encode())
        client.close()
    except Exception:
        client.close()

def serve(connection):
    """
    Sunucu soketinde sonsuz donguyle gelen baglantilari kabul eder.
    Her baglanti kendi thread'inde islenir; bu sayede /stream gibi
    surekli acik kalan bir baglanti, diger isteklerin (orn. tus tiklamalari)
    islenmesini bloklamaz.
    """
    while True:
        client, addr = connection.accept()
        # Her baglantiyi ayri thread'de isle (stream icin sart)
        t = threading.Thread(target=handle_client, args=(client,), daemon=True)
        t.start()

# ============================================================
# PROGRAM BASLANGIC NOKTASI
# ============================================================
try:
    connection = open_socket()
    serve(connection)
except KeyboardInterrupt:
    # Ctrl+C ile program durduruldugunda kaynaklari duzgunce serbest birak
    print("Durduruldu.")
    picam2.stop_recording()   # Kamera kaydini durdur
    lgpio.gpiochip_close(h)   # GPIO cipi baglantisini kapat
