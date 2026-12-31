# Denní test klapek VZT

Skript jednou denně ověří, že se zónové klapky vzduchotechniky opravdu hýbou, a na Discord napíše, jen když se něco změní.

Je pro klapky na ESPHome (prvky „Flap 1“ až „Flap N“, `web_server` zapnutý) a VZT jednotku, u které jde číst průtok přiváděného vzduchu: Atrea RD5 přes Modbus, nebo jakákoli jednotka se senzorem průtoku v Home Assistantu. Vyzkoušený je se šesti klapkami, Atreou, Loxone a ESPHome 2026.12.3. Ovládání přímo přes ESPHome a měření z Home Assistantu je zatím ověřené jen na simulovaném domě.

## Proč nestačí ESPHome

ESPHome ukazuje polohu, kterou servu **poslal**. Když je servo mrtvé, táhlo spadlé nebo klapka zaseknutá, ukazuje pořád správné číslo. Skutečný pohyb je vidět jen na VZT jednotce: po zavření jedné klapky ze šesti klesne přívod asi o 6 až 13 m³/h, nebo jednotka pokles dorovná a zvedne napětí ventilátoru asi o 100 mV.

## Jak test probíhá

1. **Kontrola překážek.** Když je některá klapka nastavená ručně, automatizace vypnutá nebo je zapnutý testovací přepínač, test se ten den vynechá. Tvoje nastavení nepřepíše.
2. **Čekání na podmínky,** nejdéle 4 hodiny. Celou minutu musí platit, že ventilátor běží, jednotka nemění režim, nevětrá naplno a dává dost vzduchu. Do té doby skript jen čte.
3. **Záloha.** Skript si uloží, co má na konci vrátit, a převezme řízení klapek.
4. **Otevření všech klapek.** Kdyby byla většina přivřená, ventilátor by jel na maximum a pohyb jedné klapky by nebyl poznat.
5. **Měření po jedné klapce:** dvakrát ji zavře a otevře, pak ji zavře a změří, otevře a změří. Jedna klapka trvá asi 3 minuty.
6. **Vyhodnocení:**

   | Co se stalo | Výsledek |
   |---|---|
   | zavření snížilo přívod aspoň o 7 m³/h (nebo zvedlo napětí o 80 mV) a otevření to vrátilo | OK |
   | nestalo se nic, ani při rozhýbání | nereaguje |
   | reagovala slabě nebo jen někdy, nebo se průtok po otevření nevrátil | nezměřeno |
   | ventilátor se zastavil, začalo větrání, změnil se režim nebo vypadlo spojení | měření se hned přeruší a později zopakuje, nejvýš třikrát |
   | nereagovala žádná klapka | chyba měření, stavy klapek se nemění |

7. **Ověření změny.** Když klapka přestala reagovat nebo se výsledek liší od minula, hned se změří podruhé. Zpráva odejde, jen když se obě měření shodnou. U nové poruchy se navíc znovu změří jedna zdravá klapka, aby se poznalo, že se nerozbilo samotné měření.
8. **Vrácení.** Klapky a automatika se vrátí do původního stavu a skript si to přečte zpátky. Když ventilátor běží bez přestávky, trvá celý test asi 25 minut.

**Když se ventilátor během testu zastaví,** skript to pozná do pár sekund a přestane klapkami hýbat. Když se do 3 minut nerozjede, klapky se vrátí do původního stavu. Skript pak zase jen čte a v dalším vhodném okně změří zbytek. Takhle se test rozdělí nejvýš na 6 částí a žádná nezačne později než 4 hodiny od spuštění. Co se nestihne, ohlásí se jako nezměřené. Porucha, kterou se nepodařilo ověřit, se nehlásí.

U Loxone skript pozná, že klapku během testu někdo nastavil ručně. Test ukončí a tvoje nastavení nechá být.

Když se test přeruší (pád, vypnutí, výpadek proudu), klapky vrátí služba `klapky-uklid`. Po výpadku proudu to udělá při startu stroje a zkouší to každou minutu, dokud se to nepovede.

## Co chodí na Discord

```
🔴 doma · klapka pracovna: nereaguje
🟢 doma · klapka pracovna: OK
🟡 doma · test klapek vynechán: ventilátor VZT stojí
🟡 doma · chyba testu klapek: nezměřeno: ložnice (reaguje jen někdy)
🟢 doma · test klapek zase proběhl celý
🔴 doma · chyba testu klapek: klapky se nepodařilo vrátit do původního stavu, zkontroluj je
```

- **Poprvé** přijde stav všech klapek, potom jen změny.
- **Vynechaný nebo nepovedený test** se hlásí také. Stejný důvod další den se neopakuje, jiný důvod ano.
- Když nejde internet, zpráva se uloží a odejde po dalším testu.
- Když neběží stroj, na kterém skript je, nepřijde nic.

## Instalace

Potřebuješ Linux se systemd (třeba Raspberry Pi OS 12), Python 3.11 nebo novější, balíček `python3-venv` a stroj ve stejné síti jako klapky a VZT.

1. Spusť instalaci jako běžný uživatel. Nainstaluje se do `~/klapky`, test se nespustí:

   ```bash
   ./instaluj.sh
   ```

2. Uprav `~/klapky/klapky.toml`: názvy klapek, adresy, způsob měření a řízení. Vysvětlivky jsou v souboru.
3. Na Discordu vytvoř webhook (nastavení kanálu, Integrations, Webhooks) a jeho adresu zapiš do `~/klapky/klapky.env` jako `DISCORD_WEBHOOK='…'`. Stejně tam patří `HA_TOKEN` nebo `LOXONE_USER` a `LOXONE_PASS`, pokud je používáš. Hodnoty nech v jednoduchých uvozovkách, jinak by se hesla se zvláštními znaky načetla špatně. **Tenhle soubor nikomu neposílej.** Kdo má webhook, může do kanálu psát.
4. Ověř nastavení. Kontrola jen čte:

   ```bash
   cd ~/klapky && set -a && . ./klapky.env && set +a && venv/bin/python klapky_test.py kontrola
   ```

5. Ve stejném okně pošli zkušební zprávu:

   ```bash
   venv/bin/python klapky_test.py zprava
   ```

6. Spusť první test. Klapky se při něm budou asi 25 minut hýbat:

   ```bash
   sudo systemctl start --no-block klapky-test && journalctl -fu klapky-test
   ```

7. Když proběhne v pořádku, zapni denní spouštění ve 12:00:

   ```bash
   sudo systemctl enable --now klapky-test.timer
   ```

## Směr klapek

Komentář ve firmwaru klapek říká, že 0 je zavřeno. Měření ukázalo opak, zavřeno je 100, a tak je nastavené i `zavreno = 100`. Když přijde „zavření průtok zvýšilo“, máš to obráceně: nastav `zavreno = 0`.

## Meze pro jinou jednotku

Výchozí čísla v `[mereni]` platí pro Atreu, která se všemi klapkami otevřenými dává asi 300 m³/h. U jiné jednotky se podívej do `~/klapky/mereni/`, kde je každý vzorek v CSV, a uprav `min_privod`, `max_odvod` a `min_pokles`. `min_pokles` musí být větší než běžné kolísání průtoku a menší než pokles po zavření jedné klapky.

## Běžné úkony

| Co chceš | Příkaz |
|---|---|
| poslední známé stavy | `~/klapky/venv/bin/python ~/klapky/klapky_test.py stav` |
| **reset:** po dalším testu poslat stav všech klapek | `~/klapky/venv/bin/python ~/klapky/klapky_test.py reset` |
| test hned | `sudo systemctl start --no-block klapky-test` |
| přerušit běžící test, klapky se vrátí | `sudo systemctl stop klapky-test` |
| co se dělo | `journalctl -u klapky-test -n 100` |
| vypnout denní test | `sudo systemctl disable --now klapky-test.timer` |

Měření starší než posledních 60 běhů skript sám maže.

## Soubory

| Soubor | K čemu |
|---|---|
| `klapky_test.py` | celý skript |
| `klapky.toml` | nastavení |
| `klapky.env` | hesla a webhook, čitelné jen pro tebe |
| `stav.json` | poslední známé stavy a neodeslané zprávy |
| `probiha.json` | existuje jen během testu, podle něj se klapky vrátí po přerušení |
| `mereni/` | naměřené vzorky |
