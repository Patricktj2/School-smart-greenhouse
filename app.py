from flask import Flask, render_template, redirect, url_for
import libcamera
from picamera2 import Picamera2
from datetime import datetime
import sqlite3
import smbus
from time import sleep
import threading
import schedule
import pigpio
from matplotlib.figure import Figure
from io import BytesIO
import base64

# Flask
app = Flask(__name__)

# GPIO / PWM opsætning med pigpio
LIGHT_1 = 12   # GPIO12 = fysisk pin 32
LIGHT_2 = 13   # GPIO13 = fysisk pin 33
PUMP    = 26   # GPIO26 = fysisk pin 37

LIGHT_PWM_FREQ  = 300
LIGHT_PWM_RANGE = 1000
LIGHT_MAX_DUTY  = 0.35

PUMP_PWM_FREQ   = 500
PUMP_PWM_RANGE  = 1000

MOISTURE_THRESHOLD = 20.0
PUMP_ON_SECONDS    = 1.5
MAX_PUMP_ATTEMPTS = 5

pi = pigpio.pi()
if not pi.connected:
    raise RuntimeError("Kunne ikke forbinde til pigpio. Start pigpiod først.")

for pin in (LIGHT_1, LIGHT_2, PUMP):
    pi.set_mode(pin, pigpio.OUTPUT)

for pin in (LIGHT_1, LIGHT_2):
    pi.set_PWM_frequency(pin, LIGHT_PWM_FREQ)
    pi.set_PWM_range(pin, LIGHT_PWM_RANGE)
    pi.set_PWM_dutycycle(pin, 0)

pi.set_PWM_frequency(PUMP, PUMP_PWM_FREQ)
pi.set_PWM_range(PUMP, PUMP_PWM_RANGE)
pi.set_PWM_dutycycle(PUMP, 0)

# Delt I2C bus 
i2c_bus = smbus.SMBus(1)
i2c_lock = threading.Lock()

# Delte tilstande / locks 
pump_lock = threading.Lock()
pump_check_lock = threading.Lock()
pump_active = threading.Event()
services_started = False

soil_measure = None
ldr = None


# Hjælpefunktioner
def clamp(value, low, high):
    return max(low, min(high, value))


def lights_off():
    pi.set_PWM_dutycycle(LIGHT_1, 0)
    pi.set_PWM_dutycycle(LIGHT_2, 0)


def set_both_lights(duty_float):
    duty_float = clamp(duty_float, 0.0, LIGHT_MAX_DUTY)
    duty = int(duty_float * LIGHT_PWM_RANGE)
    pi.set_PWM_dutycycle(LIGHT_1, duty)
    pi.set_PWM_dutycycle(LIGHT_2, duty)


def set_pump(on):
    duty = PUMP_PWM_RANGE if on else 0
    pi.set_PWM_dutycycle(PUMP, duty)


def pump_on_seconds(seconds):
    with pump_lock:
        pump_active.set()
        try:
            set_pump(True)
            sleep(seconds)
        finally:
            set_pump(False)
            pump_active.clear()


def darkness_to_duty(darkness_pct):
    return LIGHT_MAX_DUTY
#    if darkness_pct is None:
#        return 0.0

    # 0 = lyst, 100 = mørkt
    return clamp((darkness_pct / 100.0) * LIGHT_MAX_DUTY, 0.0, LIGHT_MAX_DUTY)


# SoilMoist
class SoilMoist:
    def __init__(self, i2c_addr=0x4B):
        self.soil_moisture_percent = None
        self.i2c_addr = i2c_addr

    def soil_raw_adc(self):
        try:
            with i2c_lock:
                rd = i2c_bus.read_word_data(self.i2c_addr, 0)
            data = ((rd & 0xFF) << 8) | ((rd & 0xFF00) >> 8)
            return data >> 2
        except OSError as e:
            print(f"Fejl med I2C forbindelse (SoilMoist): {e}")
            return None

    def soil_percent(self):
        raw = self.soil_raw_adc()
        if raw is None:
            return None

        # Kalibrering: 770 = tørt, 330 = vådt
        pct = (770 - raw) * 100.0 / (770 - 330)
        pct = round(clamp(pct, 0.0, 100.0), 2)
        return pct

    def insert_soilmoisture(self):
        timestamp = datetime.now().strftime("%d-%m-%Y-%H:%M:%S")
        moisture_percentage = self.soil_percent()
        if moisture_percentage is None:
            print("Ingen sensordata, hopper over database-log")
            return

        con = sqlite3.connect("greenhouse.db")
        con.execute(
            "INSERT INTO SoilMoisture (timestamp, moisture_percentage) VALUES (?, ?)",
            (timestamp, moisture_percentage),
        )
        con.commit()
        con.close()

    def continuous_measure(self):
        while True:
            self.soil_moisture_percent = self.soil_percent()
            sleep(0.5)

    def start_continuous_measure(self):
        threading.Thread(target=self.continuous_measure, daemon=True).start()

    def pump_check(self):
        if not pump_check_lock.acquire(blocking=False):
            print("Pumpetjek kører allerede, springer over")
            return

        try:
            pct = self.soil_percent()
            if pct is None:
                print("Ingen sensordata ved pumpetjek")
                return

            print(f"Fugtighed målt til {pct}%")
            self.insert_soilmoisture()

            attempts = 0
            while pct < MOISTURE_THRESHOLD:
                if attempts >= MAX_PUMP_ATTEMPTS:
                    print(f"Max vandingsforsøg ({MAX_PUMP_ATTEMPTS}) nået - stopper")
                    break
                attempts += 1
                print(f"Under {MOISTURE_THRESHOLD}% -> pumpe ON i {PUMP_ON_SECONDS} sekunder")
                pump_on_seconds(PUMP_ON_SECONDS)
                print(f"Pumpe OFF - venter 15 sekunder før næste tjek")
                sleep(15)

                pct = self.soil_percent()  # Læs fugtighed igen efter pause
                if pct is None:
                    print("Ingen sensordata efter pumpepause")
                    break

                print(f"Fugtighed efter vanding: {pct}%")
                self.insert_soilmoisture()  # Log den nye måling i databasen

                if pct >= MOISTURE_THRESHOLD:
                    print(f"Fugtighed OK ({pct}%) - stopper vanding")
                    break

        finally:
            pump_check_lock.release()

    def select_soil_percentage(self, amount):
        if isinstance(amount, int) and amount > 0:
            con = sqlite3.connect("greenhouse.db")
            cur = con.execute(
                "SELECT moisture_percentage, timestamp "
                "FROM SoilMoisture ORDER BY rowid DESC LIMIT ?",
                (amount,),
            )
            rows = cur.fetchall()
            con.close()
            return rows
        return []


# LDR
class LDR:
    def __init__(self, i2c_addr=0x48):
        self.i2c_addr = i2c_addr
        self.lys_niveau = None

    def lys_percent(self):
        try:
            with i2c_lock:
                rd = i2c_bus.read_word_data(self.i2c_addr, 0)

            data = ((rd & 0xFF) << 8) | ((rd & 0xFF00) >> 8)
            raw = data >> 2

            # Kalibrering: 0 = lyst, 900 = mørkt
            pct = (raw * 100.0) / 900.0
            return round(clamp(pct, 0.0, 100.0), 2)

        except OSError as e:
            print(f"Fejl med I2C forbindelse (LDR): {e}")
            return None

    def continuous_measure(self):
        while True:
            self.lys_niveau = self.lys_percent()
            sleep(0.2)

    def start_continuous_measure(self):
        threading.Thread(target=self.continuous_measure, daemon=True).start()


# Lys styring 
def light_loop():
    while True:
        if pump_active.is_set():
            lights_off()
            sleep(0.2)
            continue

        darkness = ldr.lys_niveau if ldr is not None else None
        duty = darkness_to_duty(darkness)
        set_both_lights(duty)
        sleep(0.2)


# Schedule opsætning
def configure_schedule():
    schedule.clear()

    # Tjek fugtighed og vand evt. hvert 5. minut
    schedule.every(5).minutes.do(
        lambda: threading.Thread(target=soil_measure.pump_check, daemon=True).start()
        if soil_measure is not None else None
    )


def schedule_loop():
    while True:
        schedule.run_pending()
        sleep(1)


# Opstart af baggrundsservices
def start_background_services():
    global services_started, soil_measure, ldr

    if services_started:
        return

    services_started = True

    try:
        soil_measure = SoilMoist()
        soil_measure.insert_soilmoisture()
        soil_measure.start_continuous_measure()
    except OSError as e:
        soil_measure = None
        print(f"Fugtighedssensor kunne ikke få forbindelse: {e}")

    try:
        ldr = LDR()
        ldr.start_continuous_measure()
    except OSError as e:
        ldr = None
        print(f"LDR sensor kunne ikke få forbindelse: {e}")

    configure_schedule()

    threading.Thread(target=light_loop, daemon=True).start()
    threading.Thread(target=schedule_loop, daemon=True).start()

    print("Baggrundsservices startet")


# Databasehjælpere
def select_images(amount):
    if isinstance(amount, int) and amount > 0:
        con = sqlite3.connect("greenhouse.db")
        cur = con.execute(
            "SELECT timestamp FROM images ORDER BY rowid DESC LIMIT ?",
            (amount,),
        )
        rows = cur.fetchall()
        con.close()
        return rows
    return []


def insert_img(timestamp):
    con = sqlite3.connect("greenhouse.db")
    con.execute("INSERT INTO images (timestamp) VALUES (?)", (timestamp,))
    con.commit()
    con.close()


def take_picture():
    datetime_img = datetime.now().strftime("%d-%m-%Y-%H:%M:%S") + ".jpg"

    picam = Picamera2()
    config = picam.create_preview_configuration(main={"size": (640, 480)})
    config["transform"] = libcamera.Transform(hflip=1, vflip=1)
    picam.configure(config)
    picam.start()
    sleep(1)
    picam.capture_file(f"static/img/{datetime_img}")
    picam.close()

    insert_img(datetime_img)


# Flask routes
@app.route("/")
def home():
    images = select_images(1)
    latest_image = images[0][0] if images else None
    return render_template(
        "home.html", 
        image=latest_image,
        lys_niveau=ldr.lys_niveau if ldr else None,
        fugtighed=soil_measure.soil_moisture_percent if soil_measure else None
        )


@app.route("/gallery/")
def gallery():
    return render_template("gallery.html", image_rows=select_images(10))


@app.route("/take_photo/")
def take_photo():
    take_picture()
    return redirect(url_for("home"))


@app.route("/soil/")
def soil():
    soil_data = soil_measure.select_soil_percentage(10) if soil_measure else []

    fig = Figure()
    ax = fig.subplots()
    ax.tick_params(axis="x", which="both", rotation=30)
    fig.subplots_adjust(bottom=0.3)
    ax.set_xlabel("Timestamps")
    ax.set_ylabel("Soil moisture %")

    if soil_data:
        x = [row[1] for row in soil_data]
        y = [row[0] for row in soil_data]
        ax.plot(x, y)
    else:
        ax.text(0.5, 0.5, "Ingen data", ha="center", va="center")

    buf = BytesIO()
    fig.savefig(buf, format="png")
    data = base64.b64encode(buf.getbuffer()).decode("ascii")

    return render_template("soil.html", soil_data=data)


@app.route("/site2/")
def site2():
    lys_niveau = ldr.lys_niveau if ldr else None
    return render_template("site2.html", lys_niveau=lys_niveau)


# Kør app
if __name__ == "__main__":
    start_background_services()
    app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False)
