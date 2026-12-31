#!/usr/bin/env python3
"""Denní funkční test zónových klapek VZT s hlášením změn na Discord.

ESPHome ukazuje jen polohu, kterou klapce poslal. Jestli se klapka opravdu
pohnula, je vidět jen na VZT jednotce: zavření jedné klapky sníží přívod nebo
zvedne napětí ventilátoru. Test proto klapky po jedné zavírá a otevírá
a sleduje reakci jednotky.

Příkazy:
  test       počká na vhodné podmínky, otestuje klapky a pošle změny
  kontrola   ukáže aktuální stav a podmínky, nic nezapisuje
  stav       vypíše poslední známé stavy
  reset      zapomene stavy, po dalším testu přijdou všechny znovu
  uklid      vrátí klapky po přerušeném testu (spouští systemd)
  zprava     pošle zkušební zprávu na Discord

Nastavení je v klapky.toml vedle skriptu (vzor klapky.priklad.toml), hesla
a webhook jen v proměnných prostředí. Podrobný popis je v README.md.
"""
import argparse
import base64
import csv
import fcntl
import http.client
import json
import os
import signal
import statistics
import sys
import time
import tomllib
import traceback
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PERIODA = 2          # s mezi vzorky
OKNO = 10            # vzorků pro ustálení a medián
ROZHYBAT = 2         # kolikrát klapku před měřením zavřít a otevřít
DRZET = 16           # s v každé poloze při rozhýbání
TOLERANCE = 3        # o kolik se smí lišit poloha přečtená z ESPHome
STABILNI = 60        # s, po které musí podmínky platit bez přerušení
PO_PRESUNU = 30      # s, nejkratší čekání na ustálení po přestavení klapky
M1_BEZI = 2000       # mV, od kterých ventilátor přívodu běží
CEKAT_BEHEM = 3      # min čekání na návrat podmínek s otevřenými klapkami, pak přestávka
VYPADEK = 10         # s bez hodnot z VZT, po kterých se měření klapky přeruší
CASTI = 6            # na kolik částí se smí test nejvýš rozdělit
NECHAT_MERENI = 60   # kolik posledních souborů s měřením nechat
MAX_DELKA = 1900     # znaků v jedné zprávě na Discord


SIGNALY = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Chyba(Exception):
    """Chyba, která smí do hlášení. Text nikdy neobsahuje přístupové údaje ani adresu webhooku."""


class Neplatne(Exception):
    """Podmínky skončily uprostřed měření klapky. Měření se hned přeruší, aby se klapkou zbytečně nehýbalo."""

    def __init__(self, druh, text):
        super().__init__(text)
        self.druh, self.text = druh, text


class Prestavka(Exception):
    """Podmínky se rychle nevrátily. Klapky jdou do původního stavu a test pokračuje v dalším okně."""

    def __init__(self, druh, text):
        super().__init__(text)
        self.druh, self.text = druh, text


class RucniZasah(Chyba):
    """Klapku během testu někdo nastavil ručně."""

    def __init__(self, n, text):
        super().__init__(text)
        self.n = n


def vsechno(*kroky):
    """Provede všechny kroky, i když některý selže. První chybu ohlásí až nakonec."""
    chyba = None
    for krok in kroky:
        try:
            krok()
        except Exception as e:
            chyba = chyba or (e if isinstance(e, Chyba) else Chyba(f"chyba programu {type(e).__name__}"))
    if chyba:
        raise chyba


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------- síť ----------

def http_pozadavek(url, *, data=None, hlavicky=None, metoda=None, timeout=5):
    """Vrátí tělo odpovědi. Jediné místo, kudy skript mluví po HTTP."""
    pozadavek = urllib.request.Request(url, data=data, headers=hlavicky or {}, method=metoda)
    with urllib.request.urlopen(pozadavek, timeout=timeout) as odpoved:
        return odpoved.read()


def nacti_json(kdo, url, **kw):
    try:
        return json.loads(http_pozadavek(url, **kw) or b"null")
    except urllib.error.HTTPError as e:
        e.close()
        raise Chyba(f"{kdo}: HTTP {e.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        raise Chyba(f"{kdo} neodpovídá") from None
    except ValueError:
        raise Chyba(f"{kdo}: nečitelná odpověď") from None


def adresa_url(adresa):
    return (adresa if adresa.startswith("http") else f"http://{adresa}").rstrip("/")


class EspHome:
    """Klapky přes web_server v ESPHome, prvky „Flap 1“ až „Flap N“."""

    def __init__(self, adresa):
        self.zaklad = adresa_url(adresa)

    def cti(self, n):
        try:
            return float(nacti_json("ESPHome", f"{self.zaklad}/number/Flap%20{n}")["value"])
        except (KeyError, TypeError, ValueError):
            raise Chyba("ESPHome: nečitelná poloha klapky") from None

    def nastav(self, n, hodnota):
        try:
            # ESPHome chce u POST hlavičku Content-Length, proto prázdná data
            http_pozadavek(f"{self.zaklad}/number/Flap%20{n}/set?value={hodnota:g}", data=b"", metoda="POST")
        except urllib.error.HTTPError as e:
            e.close()
            raise Chyba(f"ESPHome: HTTP {e.code}") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            raise Chyba("ESPHome neodpovídá") from None


class HomeAssistant:
    def __init__(self, adresa, token):
        self.zaklad, self.token = adresa_url(adresa), token

    def _volej(self, cesta, telo=None):
        return nacti_json("Home Assistant", f"{self.zaklad}/api/{cesta}",
                          data=None if telo is None else json.dumps(telo).encode(),
                          hlavicky={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})

    def stav(self, entita):
        try:
            return self._volej(f"states/{entita}")["state"]
        except (KeyError, TypeError):
            raise Chyba(f"Home Assistant: {entita} nemá stav") from None

    def cislo(self, entita):
        try:
            return float(self.stav(entita))
        except ValueError:
            raise Chyba(f"Home Assistant: {entita} nemá číselnou hodnotu") from None

    def sluzba(self, domena, sluzba, entita):
        self._volej(f"services/{domena}/{sluzba}", {"entity_id": entita})


# ---------- měření ----------

class Atrea:
    """Atrea RD5 přes Modbus TCP. Pro každý vzorek nové spojení, jednotka dlouhá spojení sama zavírá."""

    def __init__(self, adresa):
        self.adresa = adresa

    def cti(self):
        try:
            from pymodbus.client import ModbusTcpClient
            from pymodbus.exceptions import ModbusException
        except ImportError:
            raise Chyba("chybí knihovna pymodbus") from None
        klient = ModbusTcpClient(self.adresa, port=502, timeout=5)
        try:
            if not klient.connect():
                raise Chyba("Atrea neodpovídá")
            m1 = klient.read_holding_registers(10200, count=1, device_id=1)
            prutok = klient.read_input_registers(11602, count=2, device_id=1)
            rezim = klient.read_holding_registers(10705, count=1, device_id=1)
            if m1.isError() or prutok.isError() or rezim.isError():
                raise Chyba("Atrea vrátila chybu")
            return {"m1": m1.registers[0], "privod": prutok.registers[0],
                    "odvod": prutok.registers[1], "rezim": rezim.registers[0]}
        except (ModbusException, OSError):
            raise Chyba("Atrea neodpovídá") from None
        finally:
            klient.close()


class HaMereni:
    """Průtok ze senzorů Home Assistantu. Odvod, napětí ventilátoru [V] a režim jsou volitelné."""

    def __init__(self, ha, privod, odvod=None, m1=None, rezim=None):
        self.ha, self.privod, self.odvod, self.m1, self.rezim = ha, privod, odvod, m1, rezim

    def cti(self):
        return {"m1": self.ha.cislo(self.m1) * 1000 if self.m1 else None,
                "privod": self.ha.cislo(self.privod),
                "odvod": self.ha.cislo(self.odvod) if self.odvod else None,
                "rezim": self.ha.stav(self.rezim) if self.rezim else 0}


# ---------- řízení ----------

class Loxone:
    """Klapky řídí Loxone. Test je přebírá přes virtuální vstupy ručního nastavení (−1 = automatika)."""

    def __init__(self, nast, klapky, uzivatel, heslo):
        self.zaklad = adresa_url(nast["adresa"])
        self.vstupy = {int(n): uuid for n, uuid in nast["rucne"].items()}
        self.prepinac = nast.get("prepinac_testu")
        self.otevrit, self.zavrit = nast.get("otevrit", 100), nast.get("zavrit", 0)
        self.automatika = nast.get("automatika", -1)
        self.klapky = klapky
        self.hlavicky = {"Authorization": "Basic " + base64.b64encode(f"{uzivatel}:{heslo}".encode()).decode()}

    def _volej(self, cesta):
        odpoved = nacti_json("Loxone", f"{self.zaklad}/jdev/sps/io/{cesta}", hlavicky=self.hlavicky)
        try:
            ll = odpoved["LL"]
            kod = str(ll["Code"])
        except (KeyError, TypeError):
            raise Chyba("Loxone: nečitelná odpověď") from None
        if kod != "200":
            raise Chyba(f"Loxone: kód {kod}")
        return ll

    def _vystup(self, uuid, jmeno):
        # Holý dotaz na blok vrací u přepínače 0 i při zapnutí, správně je jen /all.
        for hodnota in self._volej(f"{uuid}/all").values():
            if isinstance(hodnota, dict) and hodnota.get("name") == jmeno:
                try:
                    return float(hodnota["value"])
                except (KeyError, TypeError, ValueError):
                    break
        raise Chyba(f"Loxone: chybí výstup {jmeno}")

    def _rucne(self, n):
        """Ručně nastavená hodnota klapky, nebo None. Vlastní hodnoty testu se za ruční nepovažují."""
        hodnota = self._vystup(self.vstupy[n], "Q")
        return None if hodnota in (self.automatika, self.otevrit, self.zavrit) else hodnota

    def prekazka(self):
        """None, nebo (kód, text), proč se dnes klapek nedotýkat."""
        if self.prepinac and self._vystup(self.prepinac, "O") == 1:
            return "prepinac", "je zapnuté Testování klapek"
        for n, uuid in self.vstupy.items():
            hodnota = self._vystup(uuid, "Q")
            if hodnota != self.automatika:
                return f"rucne:{n}", f"klapka {self.klapky[n]} je nastavená ručně na {hodnota:g} %"
        return None

    def uloz(self):
        return {}   # prekazka() zaručuje, že před testem bylo vše v automatice

    def zacni(self):
        if not self.prepinac:
            return
        self._volej(f"{self.prepinac}/On")
        time.sleep(3)
        if self._vystup(self.prepinac, "O") != 1:
            log("Testování klapek nejde zapnout, pokračuji bez něj")

    def posli(self, n, zavrit):
        hodnota = self._rucne(n)
        if hodnota is not None:
            raise RucniZasah(n, f"klapku {self.klapky[n]} během testu někdo nastavil ručně na {hodnota:g} %")
        self._volej(f"{self.vstupy[n]}/{self.zavrit if zavrit else self.otevrit}")

    def _vrat_klapku(self, n):
        hodnota = self._rucne(n)
        if hodnota is not None:
            log(f"klapka {self.klapky[n]} je nastavená ručně na {hodnota:g} %, nechávám ji být")
            return
        self._volej(f"{self.vstupy[n]}/{self.automatika}")

    def _over(self):
        time.sleep(3)
        if self.prepinac and self._vystup(self.prepinac, "O") == 1:
            raise Chyba("Testování klapek zůstalo zapnuté")
        for n, uuid in self.vstupy.items():
            if self._vystup(uuid, "Q") != self.automatika and self._rucne(n) is None:
                raise Chyba(f"klapka {self.klapky[n]} se nevrátila do automatiky")

    def vrat(self, ulozeno):
        kroky = [lambda n=n: self._vrat_klapku(n) for n in self.vstupy]
        if self.prepinac:
            kroky.append(lambda: self._volej(f"{self.prepinac}/Off"))
        vsechno(*kroky, self._over)


class Primo:
    """Klapky se nastavují rovnou v ESPHome. Automatizace HA, která je jinak řídí, se na dobu testu vypne."""

    def __init__(self, esp, klapky, zavreno, ha=None, automatizace=None):
        self.esp, self.klapky, self.zavreno = esp, klapky, zavreno
        self.ha, self.automatizace = ha, automatizace

    def prekazka(self):
        if self.automatizace and self.ha.stav(self.automatizace) != "on":
            return "automatizace", f"automatizace {self.automatizace} je vypnutá"
        return None

    def uloz(self):
        return {"polohy": {str(n): self.esp.cti(n) for n in self.klapky}}

    def zacni(self):
        if self.automatizace:
            self.ha.sluzba("automation", "turn_off", self.automatizace)

    def posli(self, n, zavrit):
        self.esp.nastav(n, self.zavreno if zavrit else 100 - self.zavreno)

    def _vrat_klapku(self, n, poloha):
        self.esp.nastav(n, poloha)
        time.sleep(1)
        if abs(self.esp.cti(n) - poloha) > TOLERANCE:
            raise Chyba(f"klapka {self.klapky[n]} se nevrátila do původní polohy")

    def _zapni_automatizaci(self):
        self.ha.sluzba("automation", "turn_on", self.automatizace)
        time.sleep(2)
        if self.ha.stav(self.automatizace) != "on":
            raise Chyba(f"automatizace {self.automatizace} zůstala vypnutá")

    def vrat(self, ulozeno):
        # Bez uložených poloh (poškozený soubor) klapky aspoň otevře.
        polohy = ulozeno.get("polohy") or {n: 100 - self.zavreno for n in self.klapky}
        kroky = [lambda n=int(n), p=p: self._vrat_klapku(n, p) for n, p in polohy.items() if int(n) in self.klapky]
        if self.automatizace:
            kroky.append(self._zapni_automatizaci)
        vsechno(*kroky)


# ---------- test ----------

@dataclass
class Mereni:
    stav: str | None          # "ok", "nereaguje", None = nejde rozhodnout
    druh: str = ""            # krátký kód důvodu, podle něj se pozná změna
    duvod: str = ""
    docasne: bool = False     # má smysl to hned zkusit znovu


@dataclass
class Vysledek:
    kod: str                  # "ok", "vynechan:…", "chyba:…"; podle něj se pozná změna
    text: str = ""
    klapky: dict = field(default_factory=dict)   # číslo -> "ok" / "nereaguje"


class Zapis:
    """Každý vzorek do CSV, ať jde výsledek zpětně zkontrolovat."""

    def __init__(self, slozka, klapky):
        slozka.mkdir(parents=True, exist_ok=True)
        for stary in sorted(slozka.glob("mereni_*.csv"))[:-(NECHAT_MERENI - 1)]:
            stary.unlink()
        self.klapky = list(klapky)
        self.f = open(slozka / f"mereni_{datetime.now():%Y%m%d_%H%M%S}.csv", "w", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        self.w.writerow(["cas", "faze", "klapka", "rezim", "m1_mV", "privod", "odvod"]
                        + [f"flap_{n}" for n in self.klapky])

    def radek(self, faze, n, a, polohy):
        self.w.writerow([datetime.now().strftime("%H:%M:%S"), faze, n, a["rezim"], a["m1"], a["privod"],
                         a["odvod"]] + [polohy.get(k, "") for k in self.klapky])
        self.f.flush()


def _median(vzorky, klic):
    hodnoty = [v[klic] for v in vzorky if v[klic] is not None]
    return statistics.median(hodnoty) if hodnoty else 0


def uroven(vzorky):
    """(M1, přívod) v ustáleném stavu, bez přechodu po přestavení klapky."""
    okno = vzorky[-OKNO:] if len(vzorky) > OKNO + 2 else vzorky[2:] or vzorky
    return _median(okno, "m1"), _median(okno, "privod")


def konec_urovne(vzorky, k=4):
    return _median(vzorky[-k:], "m1"), _median(vzorky[-k:], "privod")


class Prubeh:
    def __init__(self, nast, esp, mereni, rizeni, slozka):
        m = nast["mereni"]
        self.klapky = nast["klapky"]
        self.zavreno = nast["esphome"].get("zavreno", 100)
        self.min_privod = m.get("min_privod", 250)
        self.max_odvod = m.get("max_odvod", 100)
        self.min_pokles = m.get("min_pokles", 7)
        self.min_m1 = m.get("min_narust_m1", 80)
        self.max_zapis = nast.get("max_zapis_min", 60) * 60
        self.esp, self.mereni, self.rizeni, self.slozka = esp, mereni, rizeni, slozka
        self.znacka = slozka / "probiha.json"
        self.zapis = None
        self.konec = None
        self.hlidat = False      # během měření klapky přerušit při první nevhodné hodnotě
        self.rezim = None        # režim VZT na začátku měření klapky
        self.nacteno = 0         # kdy se naposledy povedlo přečíst VZT
        self.namereno = {}       # číslo -> Mereni, drží se i přes přestávky
        self.overene = set()     # klapky, u kterých změnu potvrdilo druhé měření

    # --- podmínky ---

    def nevhodne(self, a, rezim=None):
        """None, nebo (druh, text), proč se teď nedá měřit."""
        if a["m1"] is not None and a["m1"] < M1_BEZI:
            return "stoji", "ventilátor VZT stojí"
        if a["odvod"] is not None and a["odvod"] > self.max_odvod:
            return "vetrani", f"VZT větrá (odvod {a['odvod']:.0f} m³/h, nejvýš smí být {self.max_odvod})"
        if a["privod"] < 0.8 * self.min_privod:
            return "privod", f"malý přívod vzduchu ({a['privod']:.0f} m³/h)"
        if rezim is not None and a["rezim"] != rezim:
            return "rezim", "VZT změnila režim"
        return None

    def cekej(self, nejdele, krok=15):
        """Čeká, až podmínky vydrží STABILNI sekund. Vrací (vzorek nebo None, poslední důvod)."""
        konec = time.time() + nejdele
        od, videny, duvod = None, None, ("neustalene", "podmínky se neustálily")
        while True:
            try:
                a = self.mereni.cti()
                d = self.nevhodne(a)
            except Chyba as e:
                a, d = None, ("spojeni", str(e))
            if d:
                if d[0] != duvod[0]:
                    log("čekám:", d[1])
                od, duvod = None, d
            elif od is None or a["rezim"] != videny:
                od, videny = time.time(), a["rezim"]
            elif time.time() - od >= STABILNI:
                return a, None
            if time.time() >= konec:
                return None, duvod
            time.sleep(krok)

    # --- vzorkování ---

    def vzorek(self, faze, n):
        try:
            a = self.mereni.cti()
        except Chyba as e:
            log("chyba měření:", e)
            # Bez čerstvých hodnot není jisté, že ventilátor běží.
            if self.hlidat and time.time() - self.nacteno > VYPADEK:
                raise Neplatne("spojeni", "výpadky spojení s VZT") from None
            return None
        self.nacteno = time.time()
        polohy = {}
        try:
            polohy = {k: self.esp.cti(k) for k in self.klapky}
        except Chyba:
            pass
        self.zapis.radek(faze, n, a, polohy)
        if self.hlidat:
            if self.rezim is None:
                self.rezim = a["rezim"]
            # Pozor: ventilátor se může zastavit i bez změny režimu (ověřeno 31. 12. 2026).
            d = self.nevhodne(a, self.rezim)
            if d:
                raise Neplatne(*d)
        return a

    def drz(self, faze, n, sekund):
        vzorky, konec = [], time.time() + sekund
        while time.time() < konec:
            a = self.vzorek(faze, n)
            if a:
                vzorky.append(a)
            time.sleep(PERIODA)
        return vzorky

    def ustal(self, faze, n, nejmene=20, nejdele=150):
        """Vzorkuje, dokud se průtok neustálí. Vrací (vzorky, ustáleno)."""
        start, vzorky = time.time(), []
        while True:
            a = self.vzorek(faze, n)
            if a:
                vzorky.append(a)
            uplynulo = time.time() - start
            if uplynulo >= nejmene and len(vzorky) >= OKNO:
                okno = vzorky[-OKNO:]
                m1 = [v["m1"] or 0 for v in okno]
                privod = [v["privod"] for v in okno]
                if max(m1) - min(m1) <= 60 and max(privod) - min(privod) <= 15:
                    return vzorky, True
            if uplynulo >= nejdele:
                return vzorky, False
            time.sleep(PERIODA)

    def presun(self, n, zavrit, nejdele=30):
        """Pošle polohu a počká, až ji ESPHome ukáže."""
        self.rizeni.posli(n, zavrit)
        konec = time.time() + nejdele
        while time.time() < konec:
            if self.v_poloze(n, zavrit):
                return True
            time.sleep(2)
        return False

    def v_poloze(self, n, zavrit):
        cil = self.zavreno if zavrit else 100 - self.zavreno
        try:
            return abs(self.esp.cti(n) - cil) <= TOLERANCE
        except Chyba:
            return False

    # --- jedna klapka ---

    def zmer(self, n):
        self.hlidat, self.rezim, self.nacteno = True, None, time.time()
        try:
            return self._zmer(n)
        except Neplatne as e:
            log(f"  přerušeno: {e.text}")
            return Mereni(None, e.druh, e.text, True)
        finally:
            self.hlidat = False

    def _zmer(self, n):
        nazev = self.klapky[n]
        log(f"klapka {nazev}: rozhýbávám")
        poloha_ok, reagovala, vse = True, 0, []
        pred, _ = self.ustal("pred", n)
        useky, predchozi = [pred], pred
        for i in range(1, ROZHYBAT + 1):
            poloha_ok &= self.presun(n, True)
            zavr = self.drz(f"rozhybani_zavreno{i}", n, DRZET)
            poloha_ok &= self.presun(n, False)
            otev = self.drz(f"rozhybani_otevreno{i}", n, DRZET)
            (m1a, pa), (m1b, pb) = konec_urovne(predchozi), konec_urovne(zavr)
            reagovala += pb - pa <= -self.min_pokles or m1b - m1a >= self.min_m1
            predchozi = otev
            useky += [zavr, otev]
        zaklad, _ = self.ustal("otevreno_pred", n)
        poloha_ok &= self.presun(n, True)
        zavreno, ust1 = self.ustal("zavreno", n, nejmene=PO_PRESUNU)
        poloha_ok &= self.v_poloze(n, True)
        poloha_ok &= self.presun(n, False)
        otevreno, ust2 = self.ustal("otevreno", n, nejmene=PO_PRESUNU)
        useky += [zaklad, zavreno, otevreno]
        for u in useky:
            vse += u

        (m1z, pz), (m1c, pc), (m1o, po) = uroven(zaklad), uroven(zavreno), uroven(otevreno)
        log(f"  zavření: přívod {pc - pz:+.0f} m³/h, M1 {m1c - m1z:+.0f} mV; "
            f"otevření: přívod {po - pc:+.0f}, M1 {m1o - m1c:+.0f}; rozhýbání {reagovala}/{ROZHYBAT}")
        m = self.vyhodnot(poloha_ok, useky, vse, reagovala, ust1 and ust2,
                          m1c - m1z, pc - pz, m1o - m1c, po - pc)
        log(f"  => {m.stav or 'nezměřeno: ' + m.duvod}")
        return m

    def vyhodnot(self, poloha_ok, useky, vse, reagovala, ustaleno, dm1_z, dp_z, dm1_o, dp_o):
        if min(len(u) for u in useky) < 4:
            return Mereni(None, "spojeni", "výpadky spojení s VZT", True)
        for a in vse:
            d = self.nevhodne(a, vse[0]["rezim"])
            if d:
                return Mereni(None, d[0], d[1], True)
        if not poloha_ok:
            return Mereni(None, "poloha", "ESPHome nedostal polohu")
        zavreni = dp_z <= -self.min_pokles or dm1_z >= self.min_m1
        otevreni = dp_o >= self.min_pokles / 2 or dm1_o <= -self.min_m1 / 2
        if zavreni and otevreni:
            return Mereni("ok")
        if zavreni:
            return Mereni(None, "navrat", "po otevření se průtok nevrátil")
        if dp_z >= self.min_pokles or dm1_z <= -self.min_m1:
            return Mereni(None, "smer", "zavření průtok zvýšilo, zkontroluj „zavreno“ v nastavení")
        if reagovala:
            return Mereni(None, "obcas", "reaguje jen někdy")
        if not ustaleno:
            return Mereni(None, "neustalene", "průtok se neustálil", True)
        # Zdravé klapky reagovaly aspoň o 4 m³/h nebo 90 mV, mrtvé nejvýš o 1 m³/h a 0 mV (4 měření z konce 2026).
        if dp_z <= -self.min_pokles / 2 or dm1_z >= self.min_m1 / 2:
            return Mereni(None, "slabe", "slabá reakce")
        return Mereni("nereaguje")

    def zmer_s_opakovanim(self, n):
        m = Mereni(None, "cas", "došel čas")
        for pokus in range(3):
            if time.time() >= self.konec:
                return m
            # Režim se smí mezi klapkami změnit, nesmí se měnit jen během měření jedné klapky.
            if pokus or not self.hned_vhodne():
                self.pockej_chvili()
            m = self.zmer(n)
            if not m.docasne:
                return m
            log("  zkusím to znovu")
        return m

    def pockej_chvili(self):
        a, duvod = self.cekej(CEKAT_BEHEM * 60, krok=5)
        if not a:
            raise Prestavka(*duvod)

    def hned_vhodne(self):
        try:
            return self.nevhodne(self.mereni.cti()) is None
        except Chyba:
            return False

    # --- celý test ---

    def spust(self, cekat, znamy):
        """znamy = poslední stavy {číslo: "ok"/"nereaguje"}. Vždy vrátí Vysledek a klapky do původního stavu.

        Ventilátor může běžet jen pár minut z každé hodiny, proto test umí měřit po částech.
        Mezi částmi jsou klapky v původním stavu a skript jen čte.
        """
        nejpozdeji = time.time() + cekat
        self.namereno, self.overene = {}, set()
        for cast in range(1, CASTI + 1):
            try:
                duvod = self._pockej_na_okno(nejpozdeji)
                ulozeno = None if duvod else self.rizeni.uloz()
            except Chyba as e:
                if not self.namereno:
                    return Vysledek(f"chyba:{e}", str(e))
                duvod = ("spojeni", str(e))
            if duvod:
                if not self.namereno:
                    return Vysledek(f"vynechan:{duvod[0]}", duvod[1])
                return self._nedomereno(znamy, *duvod)

            if cast > 1:
                log("pokračuji v testu")
            uloz_json(self.znacka, {"zacatek": datetime.now().isoformat(timespec="seconds"), "ulozeno": ulozeno})
            self.konec = time.time() + self.max_zapis
            prestavka = None
            try:
                v = self._mer_vse(znamy)
            except Prestavka as e:
                prestavka = e
            except RucniZasah as e:
                v = Vysledek(f"chyba:rucne:{e.n}", str(e))
            except Chyba as e:
                v = Vysledek(f"chyba:{e}", str(e))
            except Exception as e:
                traceback.print_exc()
                v = Vysledek(f"chyba:program:{type(e).__name__}", f"chyba programu {type(e).__name__}")
            finally:
                vraceno = self.vrat(ulozeno)
            if prestavka:
                log(f"přestávka: {prestavka.text}")
                v = self._nedomereno(znamy, prestavka.druh, prestavka.text) if cast == CASTI or not vraceno else None
            if not vraceno:
                v.kod, v.text = NEVRACENO
            if v:
                return v

    def _pockej_na_okno(self, nejpozdeji):
        """Jen čte. None = může se měřit, jinak (kód, text), proč ne."""
        prekazka = self.rizeni.prekazka()
        if prekazka:
            return prekazka
        a, duvod = self.cekej(max(0, nejpozdeji - time.time()))
        return self.rizeni.prekazka() if a else duvod   # během čekání se to mohlo změnit

    def _mer_vse(self, znamy):
        """Změří, co ještě chybí. Při delším výpadku podmínek vyvolá Prestavka."""
        if not self.zapis:
            self.zapis = Zapis(self.slozka / "mereni", self.klapky)
        self.rizeni.zacni()
        for n in self.klapky:
            self.rizeni.posli(n, False)
        spatne = [self.klapky[n] for n in self.klapky if not self.presun(n, False)]
        if spatne:
            return Vysledek("chyba:rizeni", f"klapky neposlouchají řízení: {', '.join(spatne)}")
        log("všechny klapky otevřené, čekám na ustálení")
        while True:
            zaklad, _ = self.ustal("vse_otevreno", 0, nejmene=40, nejdele=180)
            if zaklad and not any(self.nevhodne(a, zaklad[0]["rezim"]) for a in zaklad):
                break
            if time.time() >= self.konec:
                raise Prestavka("neustalene", "podmínky se neustálily")
            self.pockej_chvili()
        privod = uroven(zaklad)[1]
        if privod < self.min_privod:
            return Vysledek("chyba:privod", f"i s otevřenými klapkami je přívod jen {privod:.0f} m³/h")

        for n in self.klapky:
            if n not in self.namereno:
                self.namereno[n] = self.zmer_s_opakovanim(n)
        stavy = [m.stav for m in self.namereno.values() if m.stav]
        if len(self.klapky) > 1 and len(stavy) == len(self.klapky) and "ok" not in stavy:
            return Vysledek("chyba:zadna", "nereagovala žádná klapka, nejspíš selhalo měření nebo řízení")
        for n in self._neoverene(znamy):
            log(f"klapka {self.klapky[n]}: změna stavu, ověřuji druhým měřením")
            if self.zmer_s_opakovanim(n).stav == self.namereno[n].stav:
                self.overene.add(n)
            else:
                self.namereno[n] = Mereni(None, "neshoda", "dvě měření se neshodla")
        self._over_kontrolni(self.namereno, znamy)
        return self._vysledek()

    def _neoverene(self, znamy):
        return [n for n, m in self.namereno.items()
                if m.stav and m.stav != znamy.get(n, "ok") and n not in self.overene]

    def _nedomereno(self, znamy, druh, text):
        """Došel čas. Nová porucha bez druhého a kontrolního měření se nehlásí."""
        nejiste = set(self._neoverene(znamy)) | set(self._nove_poruchy(self.namereno, znamy))
        for n in self.klapky:
            if n not in self.namereno or n in nejiste:
                self.namereno[n] = Mereni(None, druh, text)
        return self._vysledek()

    def _vysledek(self):
        klapky = {n: m.stav for n, m in self.namereno.items() if m.stav}
        chybi = {n: m for n, m in sorted(self.namereno.items()) if not m.stav}
        if chybi:
            return Vysledek("chyba:nezmereno:" + ",".join(f"{n}={m.druh}" for n, m in chybi.items()),
                            "nezměřeno: " + "; ".join(f"{self.klapky[n]} ({m.duvod})" for n, m in chybi.items()),
                            klapky)
        return Vysledek("ok", klapky=klapky)

    @staticmethod
    def _nove_poruchy(namereno, znamy):
        return [n for n, m in namereno.items() if m.stav == "nereaguje" and znamy.get(n) != "nereaguje"]

    def _over_kontrolni(self, namereno, znamy):
        """Nová porucha platí, jen když jiná klapka pořád reaguje. Jinak se mohlo rozbít samo měření."""
        nove = self._nove_poruchy(namereno, znamy)
        zdrave = [n for n, m in namereno.items() if m.stav == "ok"]
        if not nove or len(self.klapky) == 1:
            return
        if zdrave:
            log(f"nová porucha, pro kontrolu měřím znovu klapku {self.klapky[zdrave[0]]}")
            if self.zmer_s_opakovanim(zdrave[0]).stav == "ok":
                return
        for n in nove:
            namereno[n] = Mereni(None, "kontrola", "nereaguje, ale nepovedlo se kontrolní měření zdravé klapky")

    def vrat(self, ulozeno):
        puvodni = {s: signal.signal(s, signal.SIG_IGN) for s in SIGNALY}   # vracení už nic nepřeruší
        try:
            for _ in range(5):
                try:
                    self.rizeni.vrat(ulozeno)
                    self.znacka.unlink(missing_ok=True)
                    log("klapky vrácené do původního stavu")
                    return True
                except Chyba as e:
                    log("vrácení klapek se nepovedlo:", e)
                    time.sleep(5)
            return False
        finally:
            for s, obsluha in puvodni.items():
                signal.signal(s, obsluha or signal.SIG_DFL)


NEVRACENO = ("chyba:nevraceno", "klapky se nepodařilo vrátit do původního stavu, zkontroluj je")
PRERUSENO = ("chyba:preruseno", "test se nečekaně přerušil, klapky jsou vrácené do původního stavu")


# ---------- stav a hlášení ----------

def uloz_json(cesta, data):
    """Zápis, který přežije i výpadek proudu."""
    docasny = cesta.with_name(cesta.name + ".tmp")
    with open(docasny, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(docasny, cesta)
    fd = os.open(cesta.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def nacti_stav(cesta):
    try:
        stav = json.loads(cesta.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        os.replace(cesta, cesta.with_name(cesta.name + ".poskozeny"))
        return {}
    return stav if isinstance(stav, dict) else {}


def zpravy_o_zmenach(stav, v, stroj, klapky):
    """Porovná výsledek s uloženým stavem, stav upraví a vrátí řádky k odeslání."""
    radky = []
    ulozene = stav.setdefault("klapky", {})
    for n, novy in v.klapky.items():
        if ulozene.get(str(n)) != novy:
            radky.append(f"🟢 {stroj} · klapka {klapky[n]}: OK" if novy == "ok"
                         else f"🔴 {stroj} · klapka {klapky[n]}: nereaguje")
            ulozene[str(n)] = novy
    stary = stav.get("test", "ok")
    if v.kod != stary:
        if v.kod == "ok":
            radky.append(f"🟢 {stroj} · test klapek zase proběhl celý")
        elif v.kod.startswith("vynechan:"):
            radky.append(f"🟡 {stroj} · test klapek vynechán: {v.text}")
        else:
            barva = "🔴" if v.kod == NEVRACENO[0] else "🟡"
            radky.append(f"{barva} {stroj} · chyba testu klapek: {v.text}")
    stav["test"] = v.kod
    stav["naposledy"] = datetime.now().isoformat(timespec="seconds")
    return radky


def posli_discord(webhook, text):
    """None, nebo důvod neúspěchu bez adresy webhooku."""
    if len(text) > MAX_DELKA:
        text = text[:MAX_DELKA - 1] + "…"
    telo = json.dumps({"content": text, "allowed_mentions": {"parse": []}}, ensure_ascii=False).encode()
    try:
        http_pozadavek(webhook, data=telo, metoda="POST", timeout=10,
                       hlavicky={"Content-Type": "application/json", "User-Agent": "klapky-test/1"})
    except urllib.error.HTTPError as e:
        e.close()
        return f"HTTP {e.code}"
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        return type(e).__name__
    return None


def ohlas(cesta, v, nast, pokusu=5):
    stav = nacti_stav(cesta)
    radky = zpravy_o_zmenach(stav, v, nast["stroj"], nast["klapky"])
    for r in radky:
        log("hlásím:", r)
    fronta = stav.setdefault("fronta", [])
    if radky:
        fronta.append("\n".join(radky))
    del fronta[:-20]
    uloz_json(cesta, stav)   # dřív než odeslání, ať se zpráva neztratí
    if not fronta:
        log("žádná změna, nic neposílám")
        return
    webhook = os.environ.get(nast["webhook_promenna"])
    if not webhook:
        log(f"proměnná {nast['webhook_promenna']} není nastavená, zpráva zůstává ve frontě")
        return
    while fronta:
        for pokus in range(pokusu):
            chyba = posli_discord(webhook, fronta[0])
            if chyba is None:
                break
            log("Discord nepřijal zprávu:", chyba)
            if pokus < pokusu - 1:
                time.sleep(60)
        else:
            return
        del fronta[0]
        uloz_json(cesta, stav)


# ---------- nastavení a příkazy ----------

def nacti_nastaveni(cesta):
    try:
        with open(cesta, "rb") as f:
            nast = tomllib.load(f)
    except FileNotFoundError:
        raise Chyba(f"chybí nastavení {cesta}, vzor je v klapky.priklad.toml") from None
    except tomllib.TOMLDecodeError as e:
        raise Chyba(f"{cesta}: {e}") from None
    for sekce, klice in (("klapky", ()), ("esphome", ("adresa",)), ("mereni", ("typ",)), ("rizeni", ("typ",))):
        if not isinstance(nast.get(sekce), dict) or not nast[sekce]:
            raise Chyba(f"{cesta}: chybí sekce [{sekce}]")
        for klic in klice:
            if klic not in nast[sekce]:
                raise Chyba(f"{cesta}: v [{sekce}] chybí {klic}")
    try:
        nast["klapky"] = {int(n): str(nazev) for n, nazev in nast["klapky"].items()}
    except ValueError:
        raise Chyba(f"{cesta}: v [klapky] musí být vlevo číslo z názvu „Flap N“") from None
    if nast["esphome"].get("zavreno", 100) not in (0, 100):
        raise Chyba(f"{cesta}: „zavreno“ smí být jen 0 nebo 100")
    nast.setdefault("stroj", os.uname().nodename)
    nast.setdefault("webhook_promenna", "DISCORD_WEBHOOK")
    return nast


def z_prostredi(jmeno):
    hodnota = os.environ.get(jmeno)
    if not hodnota:
        raise Chyba(f"není nastavená proměnná {jmeno}")
    return hodnota


def potrebuj(sekce, nazev, *klice):
    for klic in klice:
        if not sekce.get(klic):
            raise Chyba(f"nastavení: v [{nazev}] chybí {klic}")


def sestav(nast, slozka):
    esp = EspHome(nast["esphome"]["adresa"])
    m, r = nast["mereni"], nast["rizeni"]
    ha = None
    if m["typ"] == "ha" or r.get("automatizace"):
        potrebuj(nast.get("homeassistant", {}), "homeassistant", "adresa")
        ha = HomeAssistant(nast["homeassistant"]["adresa"], z_prostredi("HA_TOKEN"))
    if m["typ"] == "atrea":
        potrebuj(m, "mereni", "adresa")
        mereni = Atrea(m["adresa"])
    elif m["typ"] == "ha":
        potrebuj(m, "mereni", "privod")
        mereni = HaMereni(ha, m["privod"], m.get("odvod"), m.get("m1"), m.get("rezim"))
    else:
        raise Chyba("nastavení: [mereni] typ musí být „atrea“ nebo „ha“")
    if r["typ"] == "loxone":
        potrebuj(r, "rizeni", "adresa", "rucne")
        if {int(n) for n in r["rucne"]} != set(nast["klapky"]):
            raise Chyba("nastavení: [rizeni.rucne] musí mít stejná čísla jako [klapky]")
        rizeni = Loxone(r, nast["klapky"], z_prostredi("LOXONE_USER"), z_prostredi("LOXONE_PASS"))
    elif r["typ"] == "primo":
        rizeni = Primo(esp, nast["klapky"], nast["esphome"].get("zavreno", 100), ha, r.get("automatizace"))
    else:
        raise Chyba("nastavení: [rizeni] typ musí být „loxone“ nebo „primo“")
    return Prubeh(nast, esp, mereni, rizeni, slozka)


@contextmanager
def zamek(slozka):
    with open(slozka / ".zamek", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def uklid(nast, slozka):
    """Vrátí klapky po přerušeném testu. True = není co vracet nebo se to povedlo."""
    znacka = slozka / "probiha.json"
    if not znacka.exists():
        return True
    log("předchozí test se nedokončil, vracím klapky")
    try:
        ulozeno = json.loads(znacka.read_text(encoding="utf-8"))["ulozeno"]
    except (ValueError, KeyError, TypeError):
        ulozeno = None
    if not isinstance(ulozeno, dict):
        ulozeno = {}
    try:
        vraceno = sestav(nast, slozka).vrat(ulozeno)
    except Chyba as e:
        log("chyba:", e)
        vraceno = False
    ohlas(slozka / "stav.json", Vysledek(*(PRERUSENO if vraceno else NEVRACENO)), nast, pokusu=2)
    return vraceno


def prikaz_test(nast, slozka, cekat_min):
    if not uklid(nast, slozka):
        return 1
    stav = nacti_stav(slozka / "stav.json")
    znamy = {int(n): s for n, s in stav.get("klapky", {}).items()}
    try:
        v = sestav(nast, slozka).spust(cekat_min * 60, znamy)
    except Chyba as e:
        v = Vysledek(f"chyba:{e}", str(e))
    except SystemExit:
        nevraceno = (slozka / "probiha.json").exists()
        ohlas(slozka / "stav.json", Vysledek(*(NEVRACENO if nevraceno else PRERUSENO)), nast, pokusu=1)
        raise
    except Exception as e:
        traceback.print_exc()
        v = Vysledek(f"chyba:program:{type(e).__name__}", f"chyba programu {type(e).__name__}")
    log("výsledek:", v.kod, v.text)
    ohlas(slozka / "stav.json", v, nast)
    return 1 if v.kod == NEVRACENO[0] else 0


def prikaz_kontrola(nast, slozka, cekat_min):
    t = sestav(nast, slozka)
    log("klapky v ESPHome:", ", ".join(f"{nazev}={t.esp.cti(n):g}" for n, nazev in t.klapky.items()))
    a = t.mereni.cti()
    log("VZT:", ", ".join(f"{k} {h}" for k, h in a.items()))
    log("překážka:", (t.rizeni.prekazka() or ("", "žádná"))[1])
    d = t.nevhodne(a)
    log("podmínky:", d[1] if d else "vhodné")
    if cekat_min:
        a, duvod = t.cekej(cekat_min * 60)
        log("test by teď začal" if a else f"test by se vynechal: {duvod[1]}")
    log("nic nezapsáno")
    return 0


def prikaz_stav(nast, slozka):
    stav = nacti_stav(slozka / "stav.json")
    for n, nazev in nast["klapky"].items():
        print(f"{nazev}: {stav.get('klapky', {}).get(str(n), 'zatím neznámý')}")
    print(f"poslední test: {stav.get('naposledy', 'zatím nebyl')} ({stav.get('test', '-')})")
    if stav.get("fronta"):
        print(f"neodeslaných zpráv: {len(stav['fronta'])}")
    return 0


def prikaz_reset(slozka):
    (slozka / "stav.json").unlink(missing_ok=True)
    log("stavy smazané, po dalším testu přijdou všechny znovu")
    return 0


def prikaz_zprava(nast):
    chyba = posli_discord(z_prostredi(nast["webhook_promenna"]), f"🧪 {nast['stroj']} · zkušební zpráva testu klapek")
    log("zpráva odeslaná" if chyba is None else f"zprávu se nepodařilo odeslat: {chyba}")
    return 0 if chyba is None else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Denní funkční test klapek VZT")
    ap.add_argument("--nastaveni", type=Path, default=Path(__file__).resolve().parent / "klapky.toml")
    sub = ap.add_subparsers(dest="prikaz", required=True)
    t = sub.add_parser("test", help="otestuje klapky a pošle změny")
    t.add_argument("--cekat", type=int, default=240, help="nejdelší čekání na podmínky [min]")
    k = sub.add_parser("kontrola", help="ukáže stav a podmínky, nic nezapisuje")
    k.add_argument("--cekat", type=int, default=0, help="zkusit i čekání na podmínky [min]")
    for jmeno, popis in (("stav", "poslední známé stavy"), ("reset", "zapomene stavy"),
                         ("uklid", "vrátí klapky po přerušeném testu"), ("zprava", "zkušební zpráva na Discord")):
        sub.add_parser(jmeno, help=popis)
    a = ap.parse_args(argv)
    slozka = a.nastaveni.resolve().parent

    try:
        try:
            nast = nacti_nastaveni(a.nastaveni)
        except Chyba as e:
            if a.prikaz == "test":   # jinak by denní test potichu přestal běžet
                nouzove = {"stroj": os.uname().nodename, "klapky": {}, "webhook_promenna": "DISCORD_WEBHOOK"}
                ohlas(slozka / "stav.json", Vysledek("chyba:nastaveni", "nastavení klapky.toml nejde načíst"), nouzove)
            raise
        if a.prikaz == "kontrola":
            return prikaz_kontrola(nast, slozka, a.cekat)
        if a.prikaz == "stav":
            return prikaz_stav(nast, slozka)
        if a.prikaz == "zprava":
            return prikaz_zprava(nast)
        for s in SIGNALY:
            signal.signal(s, _prerus)
        with zamek(slozka) as volno:
            if not volno:
                log("test klapek už běží")
                # uklid: s chybou, ať to systemd zkusí znovu, dokud je co vracet
                return 1 if a.prikaz != "uklid" or (slozka / "probiha.json").exists() else 0
            if a.prikaz == "reset":
                return prikaz_reset(slozka)
            if a.prikaz == "uklid":
                return 0 if uklid(nast, slozka) else 1
            return prikaz_test(nast, slozka, a.cekat)
    except Chyba as e:
        log("chyba:", e)
        return 2


def _prerus(signum, _):
    sys.exit(128 + signum)


if __name__ == "__main__":
    sys.exit(main())
