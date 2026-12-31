# Funkční test klapek VZT (`flap_test_ha.py`)

Ověří, že se zónové klapky (ESPHome „flaps“, 6 serv přes PCA9685) opravdu
fyzicky hýbou. Nepotřebuje Loxone ani Home Assistant. HA umí jen volitelně
vypnout automatizaci, která klapky řídí, a dodat senzor průtoku.

## Proč to jde jen přes VZT

ESPHome „Flap N“ je jen poslaná poloha. Firmware ji převede na servo
(v logu `MOVE pos=X% -> servo=…`), ale zpětnou vazbu nemá. Jestli se klapka
pohnula, je vidět jen na VZT jednotce:

- zavření jedné klapky ze šesti sníží přívod o 6–13 m³/h (šum ±2 m³/h),
- nebo zvedne napětí ventilátoru přívodu M1 o 100–130 mV (Atrea ho
  dorovnává jen někdy, má pásmo necitlivosti).

Proto test nejdřív otevře všechny klapky. Kdyby byla většina přivřená,
ventilátor jede na stropu a změna další klapky se neprojeví.

## Co test dělá

1. Uloží aktuální polohy klapek do `flap_test_state.json`.
2. Volitelně vypne automatizaci HA, která klapky řídí (`--pause-automation`).
3. Počká, až VZT běží a minutu nemění režim (`--wait`, výchozí 30 min).
4. Otevře všechny klapky a počká na ustálení.
5. U každé klapky:
   1. 2× ji rozhýbe (zavřít a otevřít, 16 s v každé poloze).
   2. Zavře ji, počká na ustálení a změří.
   3. Otevře ji, počká na ustálení a změří.
6. Vrátí klapky do původních poloh a zapne automatizaci zpět. Platí to
   i při chybě a po Ctrl+C. Když skript někdo zabije přes `kill -9`,
   úklid udělá hlídací proces.

Každý vzorek jde do `flap_test_<datum_cas>.csv` vedle skriptu.

## Požadavky

- Python 3.9+.
- Při měření z Atrey `pip install "pymodbus>=3.10"`.
- Firmware ESPHome s `web_server:`. Klapky se ovládají přímo přes
  `POST /number/Flap%20N/set?value=X`.
- Přístup na ESPHome, na Atreu (Modbus TCP 502) nebo na HA ze stroje,
  kde test běží.

## Spuštění

Nejdřív jen kontrola, nic se nezapíše:

```bash
python3 flap_test_ha.py --esp 192.168.1.50 --atrea 192.168.1.51 --dry-run
```

Ostrý test s Atreou. Automatizace HA, která klapky řídí, se po dobu testu vypne:

```bash
export HA_TOKEN=…   # long-lived token z profilu HA
python3 flap_test_ha.py --esp 192.168.1.50 --atrea 192.168.1.51 \
    --ha-url http://homeassistant.local:8123 --pause-automation automation.rizeni_klapek
```

Bez Atrey, s průtokem ze senzoru v HA:

```bash
python3 flap_test_ha.py --esp 192.168.1.50 --ha-url http://homeassistant.local:8123 \
    --flow-entity sensor.vzt_privod --pause-automation automation.rizeni_klapek
```

Senzor se musí obnovovat aspoň po 5 s, jinak test změnu nezachytí.

Další volby:

| Volba | Význam |
|---|---|
| `--flaps 3,5` | jen vybrané klapky |
| `--closed 0` | když je u tebe „zavřeno“ hodnota 0, ne 100 |
| `--m1-entity sensor.…` | napětí ventilátoru z HA ve voltech, doplňkový signál |
| `--min-flow 50` | od jakého přívodu VZT „běží“ |
| `--restore` | nouzově vrátí klapky z `flap_test_state.json` |

Test trvá zhruba 3 minuty na klapku.

## Směr klapek: ověř si ho

Komentář ve firmwaru říká „pos 0 = zavřeno, 100 = otevřeno“. Na instalaci,
kde test vznikl, ale měření ukázalo opak: **100 = zavřeno**. To je výchozí
`--closed 100`. Když je to u tebe obráceně, test hlásí `OBRÁCENĚ?`,
protože zavření průtok zvýší. Pak spusť test s `--closed 0`.

## Jak číst výsledek

| Výsledek | Význam |
|---|---|
| `OK` | zavření snížilo přívod nebo zvedlo M1 a otevření to vrátilo |
| `NEREAGUJE` | žádná změna ani při rozhýbání: servo, napájení, táhlo nebo zaseknutá klapka |
| `NEJASNÉ` | při rozhýbání reagovala, při měření ne, zopakuj test |
| `OBRÁCENĚ?` | zavření průtok zvýšilo, zkus opačné `--closed` |
| `neplatné (…)` | VZT změnila režim (např. větrání od WC) nebo ESPHome nepotvrdil polohu, krok se jednou opakuje |

Když nereaguje žádná klapka, je chyba spíš v měření, ovládání nebo ve směru
než ve všech šesti klapkách.

Registry Atrey RD5: `10200` napětí M1 (mV), `11602` přívod (m³/h),
`10705` aktuální režim.
