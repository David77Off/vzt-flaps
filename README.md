# Klapky vzduchotechniky

**Aktuální verze je na GitHubu: https://github.com/David77Off/vzt-flaps**
*(Current version lives on GitHub. The Bitbucket address printed on the board only points here.)*

Šest motorických klapek pro rozvod vzduchu do místností. Každou otáčí servo, řídí je jedna deska s ESP32 a firmwarem [ESPHome](https://esphome.io).

| Složka | Co v ní je |
|---|---|
| `Board/` | desky v KiCadu, `FlapsBoard` a novější `FlapsBoardV2` |
| `Control/` | firmware pro ESPHome, pro serva 966R s ovladačem PCA9685 je to `Flaps996RServo_PCA9685.yaml` |
| `3DModel/` | klapka a krabička pro 3D tisk |
| `Test/` | skript, který jednorázově ověří, že se klapky opravdu hýbou |
| [`Test/denni/`](Test/denni/README.md) | automatický denní test na Raspberry Pi, změny hlásí na Discord |
| `ShopList.txt` | nákupní seznam |

## Firmware

Vedle konfigurace vytvoř `Control/secrets.yaml` (do gitu se neukládá):

```yaml
wifi_ssid: "název sítě"
wifi_password: "heslo"
```

Pak desku připoj a spusť ve složce `Control`:

```bash
esphome run Flaps996RServo_PCA9685.yaml
```

Klapka má v ESPHome polohu 0 až 100: **0 = otevřeno, 100 = zavřeno**.
