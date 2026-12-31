"""Testy na simulovaném domě: falešný čas, HTTP (Loxone, ESPHome, HA, Discord) i VZT."""
import io
import json
import re
import signal
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import klapky_test as kt  # noqa: E402

PUVODNI_SIGNAL = signal.signal
WEBHOOK = "https://discord.test/api/webhooks/1/tajne"
LOXONE = """
stroj = "dum"
[klapky]
1 = "roh"
2 = "terasa"
3 = "ložnice"
[esphome]
adresa = "esp"
[mereni]
typ = "atrea"
adresa = "atrea"
[rizeni]
typ = "loxone"
adresa = "lox"
prepinac_testu = "sw"
[rizeni.rucne]
1 = "vi1"
2 = "vi2"
3 = "vi3"
"""
PRIMO = LOXONE.split("[rizeni]")[0] + """
[rizeni]
typ = "primo"
automatizace = "automation.klapky"
[homeassistant]
adresa = "http://ha"
"""


class Dum:
    def __init__(self):
        self.t = 0.0
        self.auto = {1: 1.0, 2: 95.0, 3: 40.0}      # % zavření podle automatiky
        self.rucne = {1: -1.0, 2: -1.0, 3: -1.0}    # Loxone, % otevření
        self.esp = dict(self.auto)
        self.prepinac = False
        self.automatizace = True
        self.mrtve = set()
        self.reaguje = lambda n: n not in self.mrtve
        self.ucinek = {1: 12, 2: 12, 3: 12}         # m³/h, o kolik zavření sníží přívod
        self.rozbite = set()                        # vstupy Loxone, které vracejí 404
        self.ha_poslouch = True
        self.vzt = lambda t: {}                     # odchylky od běžného stavu podle času
        self.zapisy = []
        self.casy = [0.0]                           # kdy se zapisovalo
        self.discord = []
        self.nejde = set()                          # hostitelé, kteří neodpovídají
        self.udalost = None                         # (čas, funkce)
        self.zaklad = 305

    # čas (nahrazuje modul time)
    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s
        if self.udalost and self.t >= self.udalost[0]:
            f, self.udalost = self.udalost[1], None
            f()

    # VZT
    def cti(self):
        self.t += 0.3
        if "atrea" in self.nejde:
            raise kt.Chyba("Atrea neodpovídá")
        a = {"m1": 4300, "privod": self.zaklad, "odvod": 90, "rezim": 1}
        for n, poloha in self.esp.items():
            if self.reaguje(n):
                a["privod"] -= self.ucinek[n] * poloha / 100
        a.update(self.vzt(self.t))
        return a

    # HTTP
    def http(self, url, *, data=None, hlavicky=None, metoda=None, timeout=5):
        self.t += 0.05
        u = urllib.parse.urlsplit(url)
        if u.hostname in self.nejde:
            raise urllib.error.URLError("mimo provoz")
        return {"lox": self._loxone, "esp": self._esphome, "ha": self._ha,
                "discord.test": self._discord}[u.hostname](u, data, hlavicky)

    def _zapsano(self, *co):
        self.zapisy.append(co)
        self.casy.append(self.t)

    def _prepocti(self):
        for n in self.esp:
            r = self.rucne[n]
            self.esp[n] = self.auto[n] if r < 0 else max(1.0, 100 - r)

    def _loxone(self, u, data, hlavicky):
        assert hlavicky["Authorization"].startswith("Basic ")
        blok, akce = re.fullmatch(r"/jdev/sps/io/(\w+)/(.+)", u.path).groups()
        if blok in self.rozbite:
            raise urllib.error.HTTPError(u.geturl(), 404, "x", {}, io.BytesIO(b""))
        if akce == "all":
            if blok == "sw":
                vystup = {"name": "O", "nr": 1, "value": int(self.prepinac)}
            else:
                vystup = {"name": "Q", "nr": 1, "value": self.rucne[int(blok[2:])]}
            return json.dumps({"LL": {"Code": "200", "value": "0", "output0": vystup}}).encode()
        self._zapsano(blok, akce)
        if blok == "sw":
            self.prepinac = akce == "On"
        else:
            self.rucne[int(blok[2:])] = float(akce)
        self._prepocti()
        return b'{"LL": {"Code": "200", "value": "1"}}'

    def _esphome(self, u, data, hlavicky):
        n = int(re.match(r"/number/Flap%20(\d+)", u.path).group(1))
        if u.path.endswith("/set"):
            self._zapsano(f"flap{n}", u.query)
            self.esp[n] = float(urllib.parse.parse_qs(u.query)["value"][0])
            return b""
        return json.dumps({"id": f"number/Flap {n}", "value": str(self.esp[n])}).encode()

    def _ha(self, u, data, hlavicky):
        assert hlavicky["Authorization"] == "Bearer token"
        if data is None:
            return json.dumps({"state": "on" if self.automatizace else "off"}).encode()
        if self.ha_poslouch:
            self.automatizace = u.path.endswith("turn_on")
        self._zapsano("automatizace", u.path.rsplit("/", 1)[1])
        return b"[]"

    def _discord(self, u, data, hlavicky):
        telo = json.loads(data)
        assert telo["allowed_mentions"] == {"parse": []}
        self.discord.append(telo["content"])
        return b""

    def v_automatice(self):
        return self.esp == self.auto and not self.prepinac and self.automatizace \
            and set(self.rucne.values()) == {-1.0}


@pytest.fixture
def dum(monkeypatch):
    d = Dum()
    monkeypatch.setattr(kt, "time", d)
    monkeypatch.setattr(kt, "http_pozadavek", d.http)
    monkeypatch.setattr(kt.Atrea, "cti", lambda self: d.cti())
    monkeypatch.setattr(kt.signal, "signal", lambda *a: None)
    for jmeno, hodnota in (("LOXONE_USER", "u"), ("LOXONE_PASS", "heslo"), ("HA_TOKEN", "token"),
                           ("DISCORD_WEBHOOK", WEBHOOK)):
        monkeypatch.setenv(jmeno, hodnota)
    return d


@pytest.fixture(params=["loxone", "primo"])
def nast(request, tmp_path):
    return _nast(tmp_path, LOXONE if request.param == "loxone" else PRIMO)


@pytest.fixture
def lox(tmp_path):
    return _nast(tmp_path, LOXONE)


def _nast(slozka, text):
    cesta = slozka / "klapky.toml"
    cesta.write_text(text, encoding="utf-8")
    return cesta


def spust(nast, *prikaz):
    return kt.main(["--nastaveni", str(nast), *prikaz])


VSE_OK = "🟢 dum · klapka roh: OK\n🟢 dum · klapka terasa: OK\n🟢 dum · klapka ložnice: OK"


def test_prvni_beh_posle_vse_dalsi_nic(dum, nast):
    assert spust(nast, "test") == 0
    assert dum.discord == [VSE_OK]
    assert dum.v_automatice()
    assert not (nast.parent / "probiha.json").exists()
    assert spust(nast, "test") == 0
    assert dum.discord == [VSE_OK]


def test_porucha_a_oprava_se_hlasi_jednou(dum, nast):
    spust(nast, "test")
    dum.mrtve = {2}
    spust(nast, "test")
    spust(nast, "test")
    assert dum.discord[1:] == ["🔴 dum · klapka terasa: nereaguje"]
    dum.mrtve = set()
    spust(nast, "test")
    spust(nast, "test")
    assert dum.discord[2:] == ["🟢 dum · klapka terasa: OK"]
    assert dum.v_automatice()


def test_reset_posle_po_dalsim_testu_vse(dum, lox):
    dum.mrtve = {2}
    spust(lox, "test")
    assert spust(lox, "reset") == 0
    assert len(dum.discord) == 1
    spust(lox, "test")
    assert dum.discord[1] == dum.discord[0]
    assert "🔴 dum · klapka terasa: nereaguje" in dum.discord[1]


def test_pri_cekani_se_nic_nezapisuje(dum, lox):
    dum.vzt = lambda t: {"m1": 0, "privod": 0, "odvod": 0} if t < 5000 else {}
    zapis_v = []
    puvodni = dum._loxone
    dum._loxone = lambda u, d, h: (zapis_v.append(dum.t) if not u.path.endswith("/all") else None, puvodni(u, d, h))[1]
    spust(lox, "test")
    assert min(zapis_v) >= 5000 + kt.STABILNI
    assert dum.discord == [VSE_OK]


@pytest.mark.parametrize("odchylka,text", [
    ({"m1": 0, "privod": 0, "odvod": 0}, "ventilátor VZT stojí"),
    ({"odvod": 205}, "VZT větrá (odvod 205 m³/h, nejvýš smí být 100)"),
    ({"privod": 175}, "malý přívod vzduchu (175 m³/h)"),
])
def test_nevhodne_podminky_vynechaji_test(dum, nast, odchylka, text):
    dum.vzt = lambda t: odchylka
    assert spust(nast, "test", "--cekat", "240") == 0
    assert dum.zapisy == []
    assert 240 * 60 <= dum.t <= 242 * 60
    assert dum.discord == [f"🟡 dum · test klapek vynechán: {text}"]
    spust(nast, "test")     # stejný důvod druhý den se neopakuje
    assert len(dum.discord) == 1
    dum.vzt = lambda t: {}
    spust(nast, "test")
    assert dum.discord[1] == VSE_OK + "\n🟢 dum · test klapek zase proběhl celý"


def test_jiny_duvod_se_hlasi(dum, lox):
    dum.vzt = lambda t: {"m1": 0, "privod": 0}
    spust(lox, "test")
    dum.vzt = lambda t: {"odvod": 205}
    spust(lox, "test")
    assert [z.split(": ")[1][:14] for z in dum.discord] == ["ventilátor VZT", "VZT větrá (odv"]


def test_rucni_nastaveni_se_neprepise(dum, lox):
    dum.rucne[3] = 40.0
    spust(lox, "test")
    assert dum.zapisy == []
    assert dum.discord == ["🟡 dum · test klapek vynechán: klapka ložnice je nastavená ručně na 40 %"]


def test_zapnute_testovani_vynecha(dum, lox):
    dum.prepinac = True
    spust(lox, "test")
    assert dum.zapisy == [] and "je zapnuté Testování klapek" in dum.discord[0]


def test_rucni_nastaveni_behem_cekani(dum, lox):
    dum.vzt = lambda t: {"m1": 0} if t < 1000 else {}
    dum.udalost = (500, lambda: dum.rucne.update({1: 10.0}))
    spust(lox, "test")
    assert dum.zapisy == [] and "klapka roh je nastavená ručně na 10 %" in dum.discord[0]


def test_vypnuta_automatizace_vynecha(dum, tmp_path):
    dum.automatizace = False
    spust(_nast(tmp_path, PRIMO), "test")
    assert dum.zapisy == [] and "automatizace automation.klapky je vypnutá" in dum.discord[0]


def test_zastaveni_ventilatoru_bez_zmeny_rezimu(dum, nast):
    """Skutečné chování Atrey 31. 12. 2026: kolem celé hodiny stojí, režim zůstává."""
    dum.mrtve = {1}
    dum.vzt = lambda t: {"m1": 0, "privod": 0, "odvod": 0} if 180 <= t < 500 else {}
    spust(nast, "test")
    assert dum.discord == ["🔴 dum · klapka roh: nereaguje\n🟢 dum · klapka terasa: OK\n🟢 dum · klapka ložnice: OK"]


def test_zmena_rezimu_se_premeri(dum, lox):
    dum.vzt = lambda t: {"rezim": 2} if 180 <= t < 400 else {}
    spust(lox, "test")
    assert dum.discord == [VSE_OK]


def test_trvala_zmena_rezimu_nevadi(dum, nast):
    """Po celé hodině Atrea najede jinak a už u toho zůstane. Porucha se i tak musí najít."""
    dum.mrtve = {3}
    dum.vzt = lambda t: {"rezim": 2} if t < 200 else {"m1": 0, "privod": 0} if t < 600 else {}
    spust(nast, "test")
    assert dum.discord == ["🟢 dum · klapka roh: OK\n🟢 dum · klapka terasa: OK\n🔴 dum · klapka ložnice: nereaguje"]


def test_zastaveni_hned_po_otevreni(dum, nast):
    dum.vzt = lambda t: {"m1": 0, "privod": 0, "odvod": 0} if 80 <= t < 900 else {}
    spust(nast, "test")
    assert dum.discord == [VSE_OK] and dum.v_automatice()


def test_trvale_zastaveni_behem_testu(dum, nast):
    spust(nast, "test")
    zacatek, od = dum.t, dum.t + 200
    dum.vzt = lambda t: {"m1": 0, "privod": 0} if t >= od else {}
    spust(nast, "test")
    assert len(dum.discord) == 2 and "ventilátor VZT stojí" in dum.discord[1]
    assert "nereaguje" not in dum.discord[1]
    assert dum.casy[-1] - od < 10 * 60      # klapky nečekají otevřené, vrátí se do automatiky
    assert abs(dum.t - zacatek - 4 * 3600) < 60   # na další okno se čeká jen čtením, celkem 4 hodiny
    assert dum.v_automatice()


@pytest.mark.parametrize("po", range(130, 330, 25))
@pytest.mark.parametrize("stoji", [100, 1500])
def test_pri_stojicim_ventilatoru_se_klapky_nehybou(dum, nast, po, stoji):
    """Ventilátor se zastaví uprostřed měření klapky: další pohyb až po rozjezdu, jinak jen návrat do automatiky."""
    dum.vzt = lambda t: {"m1": 0, "privod": 0, "odvod": 0} if po <= t < po + stoji else {}
    spust(nast, "test")
    behem = [z for z, t in zip(dum.zapisy, dum.casy[1:]) if po + 6 < t < po + stoji]
    if stoji < kt.CEKAT_BEHEM * 60:
        assert behem == []
    else:
        klapky = [z[0] for z in behem if z[0] not in ("sw", "automatizace")]
        assert len(klapky) == len(set(klapky)) == 3      # každá klapka jednou, zpátky do automatiky
    assert dum.discord == [VSE_OK] and dum.v_automatice()


def test_vypadek_mereni_zastavi_pohyb(dum, lox):
    """Bez spojení s VZT není jisté, že ventilátor běží."""
    dum.udalost = (200, lambda: dum.nejde.add("atrea"))
    spust(lox, "test")
    assert not [z for z, t in zip(dum.zapisy, dum.casy[1:]) if t > 240 and z[1] not in ("-1", "Off")]
    assert "nezměřeno" in dum.discord[0] or "vynechán" in dum.discord[0]
    assert dum.v_automatice()


def okna(beh, perioda=3600, prvni=0):
    """Ventilátor běží jen prvních `beh` sekund z každé periody (Atrea 31. 12. 2026: asi 11 minut z hodiny)."""
    return lambda t: {} if (t - prvni) % perioda < beh else {"m1": 0, "privod": 0, "odvod": 0}


def test_kratka_okna_zmeri_vse_po_castech(dum, nast):
    dum.vzt = okna(400)
    v_prestavce = []
    dum.udalost = (1800, lambda: v_prestavce.append(dum.v_automatice()))
    spust(nast, "test")
    assert dum.discord == [VSE_OK] and dum.t > 3600
    assert v_prestavce == [True] and dum.v_automatice()
    assert not (nast.parent / "probiha.json").exists()


def test_porucha_se_potvrdi_v_dalsim_okne(dum, nast):
    dum.mrtve = {2}
    dum.vzt = okna(660)
    spust(nast, "test")
    assert dum.discord == ["🟢 dum · klapka roh: OK\n🔴 dum · klapka terasa: nereaguje\n🟢 dum · klapka ložnice: OK"]
    assert dum.t > 3600


@pytest.mark.parametrize("mereni", [4, 5])      # 4. je ověření poruchy, 5. kontrola zdravé klapky
def test_neoverena_porucha_se_nehlasi(dum, nast, monkeypatch, mereni):
    """Ventilátor se zastaví nadobro dřív, než se nová porucha stihne potvrdit."""
    dum.mrtve = {3}
    puvodni, zacatky = kt.Prubeh.zmer, []

    def zmer(self, n):
        zacatky.append(n)
        if len(zacatky) == mereni:
            dum.vzt = lambda t: {"m1": 0, "privod": 0}
        return puvodni(self, n)
    monkeypatch.setattr(kt.Prubeh, "zmer", zmer)
    spust(nast, "test")
    assert zacatky == [1, 2, 3, 3, 1][:mereni]
    assert "🔴" not in dum.discord[0]
    assert "nezměřeno: ložnice (ventilátor VZT stojí)" in dum.discord[0]
    assert json.loads((nast.parent / "stav.json").read_text())["klapky"] == {"1": "ok", "2": "ok"}


def test_rucni_nastaveni_v_prestavce_ukonci_test(dum, lox):
    dum.vzt = okna(400)
    dum.udalost = (1800, lambda: (dum.rucne.update({3: 40.0}), dum._prepocti()))
    spust(lox, "test")
    assert dum.rucne == {1: -1.0, 2: -1.0, 3: 40.0} and dum.casy[-1] < 1800
    assert "🟢 dum · klapka roh: OK" in dum.discord[0]
    assert "ložnice (klapka ložnice je nastavená ručně na 40 %)" in dum.discord[0]


def test_vypadek_rizeni_v_prestavce_necha_namerene(dum, lox):
    dum.vzt = okna(400)
    dum.udalost = (1800, lambda: dum.nejde.add("lox"))
    assert spust(lox, "test") == 0
    assert "🟢 dum · klapka roh: OK" in dum.discord[0] and "nezměřeno: " in dum.discord[0]
    assert dum.v_automatice() and not (lox.parent / "probiha.json").exists()


def test_prilis_kratka_okna_nehybou_klapkami_porad(dum, lox):
    dum.vzt = okna(130, perioda=600)
    spust(lox, "test")
    assert sum(z == ("sw", "On") for z in dum.zapisy) == kt.CASTI
    assert dum.v_automatice() and "🔴" not in dum.discord[0]


@pytest.mark.parametrize("ucinek", [4, 6])
def test_slaba_reakce_neni_porucha(dum, nast, ucinek):
    dum.ucinek[2] = ucinek
    spust(nast, "test")
    assert "nezměřeno: terasa (slabá reakce)" in dum.discord[0] and "🔴" not in dum.discord[0]


def test_vetrani_behem_testu_neni_porucha(dum, nast):
    spust(nast, "test")
    od = dum.t + 200
    dum.vzt = lambda t: {"odvod": 205, "privod": 210} if t >= od else {}
    spust(nast, "test")
    assert "🔴" not in dum.discord[1] and "VZT větrá" in dum.discord[1]


def test_zamrzly_senzor_neni_porucha(dum, nast):
    """Průtok přestane reagovat uprostřed testu: kontrolní měření zdravé klapky to odhalí."""
    spust(nast, "test")
    od = dum.t + 330
    dum.vzt = lambda t: {"privod": 300} if t >= od else {}
    spust(nast, "test")
    assert "🔴" not in dum.discord[1] and "kontrolní měření" in dum.discord[1]


def test_kazda_prekazka_se_hlasi_zvlast(dum, lox):
    dum.rucne[1] = 40.0
    spust(lox, "test")
    dum.rucne[1] = 55.0         # tatáž klapka, jiné procento: nic nového
    spust(lox, "test")
    dum.rucne[1], dum.prepinac = -1.0, True
    spust(lox, "test")
    dum.rucne[2], dum.prepinac = 20.0, False
    spust(lox, "test")
    assert [z.split("vynechán: ")[1] for z in dum.discord] == [
        "klapka roh je nastavená ručně na 40 %", "je zapnuté Testování klapek",
        "klapka terasa je nastavená ručně na 20 %"]


def test_rucni_zasah_behem_testu_zustane(dum, lox):
    dum.udalost = (300, lambda: dum.rucne.update({3: 40.0}))
    assert spust(lox, "test") == 0
    assert dum.rucne == {1: -1.0, 2: -1.0, 3: 40.0} and not dum.prepinac
    assert dum.discord == ["🟡 dum · chyba testu klapek: klapku ložnice během testu někdo nastavil ručně na 40 %"]
    assert not (lox.parent / "probiha.json").exists()


def test_pozdni_uklid_necha_rucni_nastaveni(dum, lox):
    kt.uloz_json(lox.parent / "probiha.json", {"ulozeno": {}})
    dum.rucne, dum.prepinac = {1: 100.0, 2: 0.0, 3: 40.0}, True
    assert spust(lox, "uklid") == 0
    assert dum.rucne == {1: -1.0, 2: -1.0, 3: 40.0} and not dum.prepinac


def test_vraceni_pokracuje_i_kdyz_jeden_vstup_selze(dum, lox):
    dum.udalost = (300, lambda: dum.rozbite.add("vi1"))
    assert spust(lox, "test") == 1
    assert dum.rucne[2] == dum.rucne[3] == -1.0 and not dum.prepinac
    assert (lox.parent / "probiha.json").exists() and "nepodařilo vrátit" in dum.discord[0]
    dum.rozbite = set()
    assert spust(lox, "uklid") == 0 and dum.v_automatice()


def test_automatizace_se_nezapnula(dum, tmp_path):
    nast = _nast(tmp_path, PRIMO)
    dum.udalost = (300, lambda: setattr(dum, "ha_poslouch", False))
    assert spust(nast, "test") == 1
    assert (tmp_path / "probiha.json").exists() and "nepodařilo vrátit" in dum.discord[0]
    dum.ha_poslouch = True
    assert spust(nast, "uklid") == 0 and dum.v_automatice()


@pytest.mark.parametrize("obsah", ["", "null", "{}", '{"ulozeno": {}}'])
def test_poskozena_znacka_zapne_automatizaci(dum, tmp_path, obsah):
    nast = _nast(tmp_path, PRIMO)
    (tmp_path / "probiha.json").write_text(obsah)
    dum.automatizace = False
    assert spust(nast, "uklid") == 0
    assert dum.automatizace and set(dum.esp.values()) == {0}
    assert not (tmp_path / "probiha.json").exists()


def test_signal_behem_vraceni_ho_neprerusi(dum, lox, monkeypatch):
    monkeypatch.setattr(kt.signal, "signal", PUVODNI_SIGNAL)
    puvodni = {s: signal.getsignal(s) for s in kt.SIGNALY}
    over = kt.Loxone._over

    def s_prerusenim(self):
        signal.raise_signal(signal.SIGINT)
        over(self)
    monkeypatch.setattr(kt.Loxone, "_over", s_prerusenim)
    try:
        assert spust(lox, "test") == 0
        assert signal.getsignal(signal.SIGTERM) is kt._prerus
    finally:
        for s, obsluha in puvodni.items():
            signal.signal(s, obsluha)
    assert dum.v_automatice() and dum.discord == [VSE_OK]


def test_rozbite_nastaveni_se_ohlasi_jednou(dum, lox):
    lox.write_text("[klapky", encoding="utf-8")
    assert spust(lox, "test") == 2
    assert spust(lox, "test") == 2
    assert len(dum.discord) == 1 and dum.discord[0].endswith("nastavení klapky.toml nejde načíst")


def test_nereaguje_zadna_je_chyba_mereni(dum, nast):
    spust(nast, "test")
    dum.mrtve = {1, 2, 3}
    spust(nast, "test")
    assert dum.discord[1:] == [
        "🟡 dum · chyba testu klapek: nereagovala žádná klapka, nejspíš selhalo měření nebo řízení"]
    dum.mrtve = set()
    spust(nast, "test")
    assert dum.discord[2:] == ["🟢 dum · test klapek zase proběhl celý"]


def test_obcasna_reakce_neni_porucha(dum, lox):
    """První měření klapku nezachytí, ověřovací už ano: stav se nemění."""
    spust(lox, "test")
    zacatek = dum.t
    dum.reaguje = lambda n: n != 3 or dum.t > zacatek + 700
    spust(lox, "test")
    assert dum.discord[1:] == ["🟡 dum · chyba testu klapek: nezměřeno: ložnice (dvě měření se neshodla)"]


def test_obraceny_smer(dum, tmp_path):
    spust(_nast(tmp_path, PRIMO.replace('adresa = "esp"', 'adresa = "esp"\nzavreno = 0')), "test")
    assert "zkontroluj „zavreno“" in dum.discord[0] and "nereaguje" not in dum.discord[0]


def test_malo_vzduchu_s_otevrenymi(dum, nast):
    dum.zaklad = 230
    spust(nast, "test")
    assert "i s otevřenými klapkami je přívod jen 2" in dum.discord[0]
    assert dum.v_automatice()


@pytest.mark.parametrize("host,text", [("lox", "Loxone neodpovídá"), ("atrea", "Atrea neodpovídá")])
def test_vypadek_pred_testem(dum, lox, host, text):
    dum.nejde = {host}
    assert spust(lox, "test") == 0
    assert text in dum.discord[0] and dum.zapisy == []


def test_vypadek_esphome_behem_testu(dum, lox):
    spust(lox, "test")
    dum.udalost = (dum.t + 200, lambda: dum.nejde.add("esp"))
    spust(lox, "test")
    assert "nereaguje" not in dum.discord[1] and "ESPHome nedostal polohu" in dum.discord[1]
    assert dum.v_automatice()


def test_nevracene_klapky_a_uklid(dum, lox):
    dum.udalost = (300, lambda: dum.nejde.add("lox"))
    assert spust(lox, "test") == 1
    assert dum.discord == ["🔴 dum · chyba testu klapek: klapky se nepodařilo vrátit do původního stavu, zkontroluj je"]
    assert (lox.parent / "probiha.json").exists()
    assert spust(lox, "uklid") == 1
    assert len(dum.discord) == 1        # opakované pokusy nezaplaví kanál
    dum.nejde = set()
    assert spust(lox, "uklid") == 0
    assert dum.v_automatice() and "klapky jsou vrácené" in dum.discord[1]
    assert spust(lox, "uklid") == 0
    assert len(dum.discord) == 2


class Vypadek(BaseException):
    pass


def test_vypadek_proudu_behem_testu(dum, nast, monkeypatch):
    def vypadek():
        raise Vypadek
    dum.udalost = (300, vypadek)
    with monkeypatch.context() as m:
        m.setattr(kt.Prubeh, "vrat", lambda self, u: False)   # při výpadku se nic neuklidí
        with pytest.raises(Vypadek):
            spust(nast, "test")
    assert not dum.v_automatice()
    assert spust(nast, "uklid") == 0
    assert dum.v_automatice()
    assert "test se nečekaně přerušil" in dum.discord[0]


def test_zastaveni_sluzby_behem_testu(dum, nast):
    dum.udalost = (300, lambda: kt._prerus(15, None))
    with pytest.raises(SystemExit):
        spust(nast, "test")
    assert dum.v_automatice()
    assert "test se nečekaně přerušil" in dum.discord[0]


def test_zprava_se_pri_vypadku_internetu_neztrati(dum, lox):
    dum.nejde = {"discord.test"}
    spust(lox, "test")
    dum.nejde = set()
    dum.mrtve = {1}
    spust(lox, "test")
    assert dum.discord == [VSE_OK, "🔴 dum · klapka roh: nereaguje"]


def test_tajne_udaje_nejsou_v_logu_ani_souborech(dum, lox, capsys, monkeypatch):
    def odmitni(u, d, h):
        raise urllib.error.HTTPError(u.geturl(), 404, "x", {}, io.BytesIO(b""))
    monkeypatch.setattr(dum, "_discord", odmitni)
    spust(lox, "test")
    vse = capsys.readouterr().out + "".join(f.read_text(encoding="utf-8") for f in lox.parent.glob("*.json"))
    assert "HTTP 404" in vse and "tajne" not in vse and "heslo" not in vse


def test_kontrola_nic_nezapisuje(dum, nast, capsys):
    assert spust(nast, "kontrola", "--cekat", "5") == 0
    assert dum.zapisy == [] and dum.discord == []
    assert [f.name for f in nast.parent.iterdir()] == ["klapky.toml"]
    assert "test by teď začal" in capsys.readouterr().out


def test_chyba_programu_se_ohlasi(dum, lox, monkeypatch):
    monkeypatch.setattr(kt.Prubeh, "zmer", lambda *a: 1 / 0)
    assert spust(lox, "test") == 0
    assert dum.discord == ["🟡 dum · chyba testu klapek: chyba programu ZeroDivisionError"]
    assert dum.v_automatice()


def test_soubezny_beh(dum, lox):
    with kt.zamek(lox.parent) as volno:
        assert volno
        assert spust(lox, "test") == 1
        assert spust(lox, "uklid") == 0
    assert dum.zapisy == [] and dum.discord == []
    (lox.parent / "probiha.json").write_text("{}")
    with kt.zamek(lox.parent):
        assert spust(lox, "uklid") == 1      # systemd to zkusí znovu


def test_stare_mereni_se_maze(dum, lox):
    slozka = lox.parent / "mereni"
    slozka.mkdir()
    for i in range(80):
        (slozka / f"mereni_20200101_{i:06}.csv").write_text("")
    spust(lox, "test")
    assert len(list(slozka.iterdir())) == kt.NECHAT_MERENI


def test_vzorove_nastaveni_je_platne(dum):
    vzor = Path(kt.__file__).parent / "klapky.priklad.toml"
    kt.sestav(kt.nacti_nastaveni(vzor), vzor.parent)


@pytest.mark.parametrize("puvodni,novy,text", [
    ('typ = "atrea"', 'typ = "x"', "[mereni] typ"),
    ('3 = "vi3"', "", "stejná čísla"),
    ('1 = "roh"', 'a = "roh"', "musí být vlevo číslo"),
])
def test_chybne_nastaveni_srozumitelne(dum, tmp_path, capsys, puvodni, novy, text):
    spust(_nast(tmp_path, LOXONE.replace(puvodni, novy)), "kontrola")
    assert text in capsys.readouterr().out


def test_zapisy_jsou_casove_omezene(dum, tmp_path):
    nast = _nast(tmp_path, "max_zapis_min = 5\n" + LOXONE)
    spust(nast, "test")
    assert dum.t < 60 + 5 * 60 + 5 * 60
    assert "ložnice (došel čas)" in dum.discord[0] and "🟢 dum · klapka roh: OK" in dum.discord[0]
    assert dum.v_automatice()
