"""Funkční test zónových klapek VZT (ESPHome „flaps“, 6 serv) bez Loxone.

Ověří, že se klapky opravdu fyzicky hýbou. ESPHome „Flap N“ je jen poslaná
poloha (firmware ji převede na servo, zpětnou vazbu nemá), takže pohyb je
vidět jen na reakci VZT jednotky: zavření jedné klapky sníží přívod
(u Atrey RD5 se 6 klapkami o 6–13 m³/h, šum ±2) nebo zvedne napětí
ventilátoru M1 (Atrea ho dorovnává jen někdy, má pásmo necitlivosti).

Postup:
1. Uloží aktuální polohy klapek, volitelně vypne automatizaci v Home
   Assistantu, která klapky řídí (jinak by test přepisovala).
2. Počká, až VZT běží a nemění režim.
3. Všechny klapky plně otevře (nejmenší odpor, ventilátor daleko od stropu,
   jinak se změna jedné klapky neprojeví) a počká na ustálení.
4. Po jedné klapce: 2× rozhýbat (zavřít/otevřít, 16 s v každé poloze),
   ustálit; pak zavřít, ustálit, změřit; otevřít, ustálit, změřit.
   OK = zavření sníží přívod o >= 7 m³/h (nebo zvedne M1 o >= 80 mV)
   a otevření to vrátí.
5. Na konci (i při chybě, Ctrl+C, SIGTERM a přes hlídací proces i po
   kill -9) vrátí klapky do původních poloh a automatizaci zapne zpět.

Měření (jedno z):
  --atrea IP          Atrea RD5 přes Modbus TCP (M1, přívod, režim), nejlepší
  --flow-entity ID    senzor přívodu v HA (musí se obnovovat aspoň po 5 s)

Ovládání klapek jde přímo přes web_server ESPHome (POST /number/Flap%20N/set).

Příklady:
  python3 flap_test_ha.py --esp 192.168.1.50 --atrea 192.168.1.51 --dry-run
  HA_TOKEN=… python3 flap_test_ha.py --esp 192.168.1.50 --atrea 192.168.1.51 \
      --ha-url http://homeassistant.local:8123 --pause-automation automation.klapky
  python3 flap_test_ha.py --esp … --atrea … --flaps 3,5      # jen vybrané klapky
  python3 flap_test_ha.py --esp … --restore                  # nouzové vrácení

Každý vzorek jde do CSV flap_test_<datum_cas>.csv vedle skriptu.
"""
import argparse
import csv
import json
import os
import signal
import statistics
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

MIN_DM1 = 80     # mV: nárůst M1 po zavření
MIN_DSUP = 7     # m³/h: pokles přívodu po zavření (šum ±2)
TOL = 3          # tolerance zpětně přečtené polohy v ESPHome
PERIOD = 2       # s mezi vzorky
WIN = 10         # vzorků pro ustálení a medián (= 20 s)
EXERCISE = 2     # kolikrát klapku před měřením rozhýbat
EX_HOLD = 16     # s v každé poloze při rozhýbání
DIR = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(DIR, "flap_test_state.json")


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def url(host):
    return host if host.startswith("http") else f"http://{host}"


class Esp:
    """web_server ESPHome. URL /number/flap_N je zastaralé (ruší se v 2026.7.0)."""

    def __init__(self, host):
        self.base = url(host).rstrip("/")

    def get(self, n):
        with urllib.request.urlopen(f"{self.base}/number/Flap%20{n}", timeout=3) as r:
            return float(json.load(r)["value"])

    def set(self, n, v):
        # ESPHome chce u POST Content-Length, proto data=b""
        req = urllib.request.Request(f"{self.base}/number/Flap%20{n}/set?value={v:g}", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()


class Ha:
    def __init__(self, base, token):
        self.base, self.token = url(base).rstrip("/"), token

    def _req(self, path, body=None):
        req = urllib.request.Request(f"{self.base}/api/{path}",
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)

    def state(self, entity):
        return self._req(f"states/{entity}")["state"]

    def call(self, domain, service, entity):
        self._req(f"services/{domain}/{service}", {"entity_id": entity})


class AtreaMeter:
    """Atrea RD5 přes Modbus TCP: M1 (10200), přívod (11602), režim (10705)."""

    def __init__(self, host):
        from pymodbus.client import ModbusTcpClient  # pymodbus >= 3.10 (device_id=)
        self.client, self.host = ModbusTcpClient, host

    def read(self):
        c = self.client(self.host, port=502, timeout=5)
        c.connect()
        try:
            m1 = c.read_holding_registers(10200, count=1, device_id=1).registers[0]
            sup = c.read_input_registers(11602, count=1, device_id=1).registers[0]
            mode = c.read_holding_registers(10705, count=1, device_id=1).registers[0]
            return {"m1": m1, "sup": sup, "mode": mode}
        finally:
            c.close()


class HaMeter:
    """Přívod (a volitelně napětí M1 ve V) ze senzorů HA. Režim nezná (vždy 0)."""

    def __init__(self, ha, flow, m1=None):
        self.ha, self.flow, self.m1 = ha, flow, m1

    def read(self):
        m1 = float(self.ha.state(self.m1)) * 1000 if self.m1 else 0
        return {"m1": m1, "sup": float(self.ha.state(self.flow)), "mode": 0}


class Test:
    def __init__(self, args, esp, meter):
        self.a, self.esp, self.meter = args, esp, meter
        self.flaps = [int(x) for x in args.flaps.split(",")]
        self.closed = args.closed
        self.open = 100 - args.closed
        self.rec = None

    def flaps_all(self):
        return {n: self.esp.get(n) for n in self.flaps}

    def sample(self, phase, flap):
        try:
            m = self.meter.read()
        except Exception as e:
            log("chyba čtení měření:", e)
            return None
        try:
            fl = self.flaps_all()
        except Exception:
            fl = {}
        self.rec.writerow([datetime.now().strftime("%H:%M:%S"), phase, flap, m["mode"], round(m["m1"]),
                           m["sup"]] + [fl.get(n, "") for n in self.flaps])
        self.csvf.flush()
        return m

    def hold(self, phase, flap, seconds):
        out, end = [], time.time() + seconds
        while time.time() < end:
            s = self.sample(phase, flap)
            if s:
                out.append(s)
            time.sleep(PERIOD)
        return out

    def settle(self, phase, flap, min_s=20, max_s=150):
        """Vzorkuje, dokud se M1 a přívod neustálí. Vrací (vzorky, ustáleno)."""
        t0, hist = time.time(), []
        while True:
            s = self.sample(phase, flap)
            if s:
                hist.append(s)
            el = time.time() - t0
            if el >= min_s and len(hist) >= WIN:
                w = hist[-WIN:]
                if (max(x["m1"] for x in w) - min(x["m1"] for x in w) <= 60
                        and max(x["sup"] for x in w) - min(x["sup"] for x in w) <= 15):
                    return hist, True
            if el >= max_s:
                return hist, False
            time.sleep(PERIOD)

    def wait_ready(self, max_s, stable_s=60):
        """Čeká, až VZT běží (přívod >= --min-flow) a režim se stable_s nemění."""
        end, mode, since, told = time.time() + max_s, None, None, False
        while time.time() < end:
            try:
                m = self.meter.read()
            except Exception as e:
                log("chyba čtení měření:", e)
                time.sleep(10)
                continue
            if m["sup"] >= self.a.min_flow:
                if m["mode"] != mode:
                    mode, since = m["mode"], time.time()
                elif time.time() - since >= stable_s:
                    return m
            else:
                mode = None
                if not told:
                    log(f"čekám na VZT: přívod {m['sup']:.0f} m³/h (min {self.a.min_flow}), nejdéle {max_s // 60} min")
                    told = True
            time.sleep(5)
        return None

    def move(self, n, v, timeout=30):
        self.esp.set(n, v)
        end = time.time() + timeout
        while time.time() < end:
            try:
                if abs(self.esp.get(n) - v) <= TOL:
                    return True
            except Exception:
                pass
            time.sleep(1)
        return False

    def test_flap(self, n, base):
        log(f"--- klapka {n}: rozhýbávám {EXERCISE}× zavřít/otevřít")
        ex, ex_ok, prev, ex_hist, got = [], 0, base, [], True
        for i in range(1, EXERCISE + 1):
            g1 = self.move(n, self.closed)
            hc = self.hold(f"rozhyb_zav{i}", n, EX_HOLD)
            g2 = self.move(n, self.open)
            ho = self.hold(f"rozhyb_otv{i}", n, EX_HOLD)
            pm, ps = end_level(prev)
            cm, cs = end_level(hc)
            ex.append(cs - ps)
            ex_ok += int(g1 and g2 and (cs - ps <= -MIN_DSUP or cm - pm >= MIN_DM1))
            got = got and g1 and g2
            prev, ex_hist = ho, ex_hist + hc + ho
        log(f"  rozhýbání: Δ přívod při zavření {', '.join(f'{x:+.0f}' for x in ex)} m³/h, reagovalo {ex_ok}/{EXERCISE}")
        base, _ = self.settle("otevreno_pred", n)
        b_m1, b_sup = level(base)
        got = self.move(n, self.closed) and got
        h_c, st_c = self.settle("zavreno", n)
        c_m1, c_sup = level(h_c)
        got = self.move(n, self.open) and got
        h_o, st_o = self.settle("otevreno", n)
        o_m1, o_sup = level(h_o)
        d_c, s_c = c_m1 - b_m1, c_sup - b_sup
        d_o, s_o = o_m1 - c_m1, o_sup - c_sup
        modes = {x["mode"] for x in ex_hist + base[-WIN:] + h_c + h_o}
        react = d_c >= MIN_DM1 or s_c <= -MIN_DSUP
        back = d_o <= -MIN_DM1 / 2 or s_o >= MIN_DSUP / 2
        if not got:
            verdict = "neplatné (ESPHome polohu nepotvrdil)"
        elif len(modes) > 1:
            verdict = f"neplatné (VZT změnila režim {sorted(modes)})"
        elif react and back:
            verdict = "OK"
        elif react:
            verdict = "OK? (po otevření se VZT nevrátila)"
        elif s_c >= MIN_DSUP or d_c <= -MIN_DM1:
            verdict = f"OBRÁCENĚ? (zavření průtok zvýšilo, zkus --closed {100 - self.closed})"
        elif ex_ok:
            verdict = f"NEJASNÉ (měření nereagovalo, rozhýbání {ex_ok}/{EXERCISE})"
        else:
            verdict = "NEREAGUJE"
        if verdict.startswith(("OK", "NEREAGUJE")) and not (st_c and st_o):
            verdict += " (VZT se neustálila)"
        log(f"  zavřeno: M1 {c_m1 / 1000:.2f} V (Δ {d_c:+.0f} mV), přívod {c_sup:.0f} (Δ {s_c:+.0f}); "
            f"otevřeno: M1 {o_m1 / 1000:.2f} V (Δ {d_o:+.0f} mV), přívod {o_sup:.0f} => {verdict}")
        return (n, d_c, s_c, d_o, f"{ex_ok}/{EXERCISE}", verdict), h_o

    def run(self):
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        self.csvf = open(os.path.join(DIR, f"flap_test_{stamp}.csv"), "w", newline="")
        self.rec = csv.writer(self.csvf)
        self.rec.writerow(["cas", "faze", "klapka", "rezim", "m1_mV", "privod"] + [f"flap_{n}" for n in self.flaps])
        if not self.wait_ready(self.a.wait * 60):
            log("VZT neběží nebo mění režim, test zrušen")
            return []
        bad = [n for n in self.flaps if not self.move(n, self.open)]
        if bad:
            log("ESPHome nepotvrdil otevření klapek:", bad)
            return []
        log("všechny klapky otevřené, čekám na ustálení")
        base, st = self.settle("vse_otevreno", 0, min_s=40, max_s=180)
        m1, sup = level(base)
        log(f"výchozí stav: M1 {m1 / 1000:.2f} V, přívod {sup:.0f} m³/h" + ("" if st else " (neustáleno)"))
        results = []
        for n in self.flaps:
            for attempt in (1, 2):
                try:
                    m = self.meter.read()
                except Exception as e:
                    log("chyba čtení měření:", e)
                    m = {"sup": 0, "mode": None}
                if m["sup"] < self.a.min_flow or (base and m["mode"] != base[-1]["mode"]):
                    log("  VZT mimo výchozí stav")
                    if not self.wait_ready(self.a.wait * 60):
                        log("VZT se nevrátila do výchozího stavu, test končí")
                        return results
                    base, _ = self.settle("vse_otevreno", 0, min_s=40, max_s=180)
                r, base = self.test_flap(n, base)
                if not r[-1].startswith("neplatné (VZT změnila") or attempt == 2:
                    break
                log("  opakuji klapku")
            results.append(r)
        return results


def level(hist):
    w = hist[-WIN:] if len(hist) > WIN + 2 else hist[2:] or hist  # bez přechodu po přestavení
    return statistics.median(x["m1"] for x in w), statistics.median(x["sup"] for x in w)


def end_level(h, k=4):
    w = h[-k:]
    if not w:
        return float("nan"), float("nan")
    return statistics.median(x["m1"] for x in w), statistics.median(x["sup"] for x in w)


def restore(esp, ha, args):
    """Vrátí klapky do poloh z flap_test_state.json a zapne automatizaci, pokud běžela."""
    try:
        st = json.load(open(STATE))
    except FileNotFoundError:
        log("není uložený stav (flap_test_state.json), nic nevracím")
        return
    ok = True
    for n, v in st["pos"].items():
        for _ in range(5):
            try:
                esp.set(int(n), v)
                break
            except Exception as e:
                log("chyba vracení klapky", n, e)
                time.sleep(3)
        else:
            ok = False
    if st.get("automation") and st.get("automation_on"):
        try:
            ha.call("automation", "turn_on", st["automation"])
            log("automatizace", st["automation"], "zapnuta zpět")
        except Exception as e:
            ok = False
            log("POZOR: automatizaci", st["automation"], "se nepodařilo zapnout:", e)
    if ok:
        log("klapky vráceny do původních poloh")
        os.remove(STATE)
    else:
        log("!!! NĚCO SE NEVRÁTILO, zkontroluj ručně nebo zopakuj --restore")


def watchdog(pid, mark, esp, ha, args):
    """Hlídá hlavní proces; když skončí bez úklidu (kill -9), vrátí klapky."""
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(5)
    if os.path.exists(mark):
        os.remove(mark)
        return 0
    log(f"hlavní proces {pid} skončil bez úklidu, vracím klapky")
    restore(esp, ha, args)
    return 0


def main():
    ap = argparse.ArgumentParser(description="Funkční test klapek VZT (ESPHome flaps)")
    ap.add_argument("--esp", required=True, help="adresa ESPHome flaps (web_server)")
    ap.add_argument("--atrea", help="IP Atrey RD5 (Modbus TCP 502) pro měření")
    ap.add_argument("--ha-url", help="Home Assistant, např. http://homeassistant.local:8123 (token v HA_TOKEN)")
    ap.add_argument("--flow-entity", help="senzor přívodu v HA [m³/h], když není --atrea")
    ap.add_argument("--m1-entity", help="volitelně senzor napětí ventilátoru přívodu v HA [V]")
    ap.add_argument("--pause-automation", help="automatizace HA, která klapky řídí; během testu se vypne")
    ap.add_argument("--flaps", default="1,2,3,4,5,6", help="čísla klapek (Flap N v ESPHome)")
    ap.add_argument("--closed", type=int, default=100, choices=(0, 100),
                    help="hodnota Flap N pro zavřeno (u RD35NG naměřeno 100; komentář ve firmwaru tvrdí opak)")
    ap.add_argument("--min-flow", type=float, default=50, help="min. přívod, aby VZT „běžela“ [m³/h]")
    ap.add_argument("--wait", type=int, default=30, help="nejdelší čekání na VZT [min]")
    ap.add_argument("--dry-run", action="store_true", help="jen kontrola, nic nezapisuje")
    ap.add_argument("--restore", action="store_true", help="vrátit klapky z flap_test_state.json")
    ap.add_argument("--watchdog", nargs=2, metavar=("PID", "MARK"), help=argparse.SUPPRESS)
    args = ap.parse_args()

    esp = Esp(args.esp)
    ha = Ha(args.ha_url, os.environ.get("HA_TOKEN", "")) if args.ha_url else None
    if args.pause_automation and not (ha and ha.token):
        sys.exit("--pause-automation potřebuje --ha-url a HA_TOKEN")
    if args.watchdog:
        return watchdog(int(args.watchdog[0]), args.watchdog[1], esp, ha, args)
    if args.restore:
        restore(esp, ha, args)
        return 0
    if args.atrea:
        meter = AtreaMeter(args.atrea)
    elif args.flow_entity and ha:
        meter = HaMeter(ha, args.flow_entity, args.m1_entity)
    else:
        sys.exit("zadej měření: --atrea IP, nebo --ha-url + HA_TOKEN + --flow-entity")
    if os.path.exists(STATE):
        sys.exit("existuje flap_test_state.json z nedokončeného testu, nejdřív spusť --restore")

    t = Test(args, esp, meter)
    pos = t.flaps_all()
    m = meter.read()
    log("klapky v ESPHome:", ", ".join(f"{n}={v:g}" for n, v in pos.items()))
    log(f"VZT: režim {m['mode']}, M1 {m['m1'] / 1000:.2f} V, přívod {m['sup']:.0f} m³/h")
    auto_on = None
    if args.pause_automation:
        auto_on = ha.state(args.pause_automation) == "on"
        log("automatizace", args.pause_automation, "je", "zapnutá" if auto_on else "vypnutá")
    if args.dry_run:
        log("dry-run: nic nezapsáno")
        return 0

    json.dump({"pos": pos, "automation": args.pause_automation, "automation_on": auto_on}, open(STATE, "w"))
    mark = os.path.join(DIR, f".flap_test_done_{os.getpid()}")
    subprocess.Popen([sys.executable, os.path.abspath(__file__)] + sys.argv[1:] + ["--watchdog", str(os.getpid()), mark],
                     start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=open(os.path.join(DIR, "flap_test.watchdog.log"), "a"), stderr=subprocess.STDOUT,
                     env=os.environ.copy())
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: sys.exit(1))

    results = []
    try:
        if auto_on:
            ha.call("automation", "turn_off", args.pause_automation)
            log("automatizace", args.pause_automation, "vypnuta po dobu testu")
        results = t.run()
    finally:
        restore(esp, ha, args)
        open(mark, "w").close()

    log("=== souhrn ===")
    for n, d_c, s_c, d_o, ex, verdict in results:
        log(f"klapka {n}: rozhýbání {ex}; zavření Δ M1 {d_c:+5.0f} mV, Δ přívod {s_c:+4.0f}; "
            f"otevření Δ M1 {d_o:+5.0f} mV  {verdict}")
    if results and all(r[-1].startswith(("NEREAGUJE", "OBRÁCENĚ")) for r in results):
        log("POZOR: nereaguje žádná klapka, spíš chyba měření, ovládání nebo obrácený směr (--closed) než všech šest klapek")
    return 0


if __name__ == "__main__":
    sys.exit(main())
