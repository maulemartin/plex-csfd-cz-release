# Plex ČSFD CZ

Původní verzi vytvořil Martin Maule. Zdrojový kód je dostupný pod [licencí MIT](LICENSE). [Profil autora na GitHubu](https://github.com/maulemartin)

Plex ČSFD CZ je samostatná aplikace pro Docker Plex na Raspberry Pi nebo Debianu. Potvrzené skóre ČSFD zapisuje do záhlaví popisu a udržuje žebříčky a filtr 80 %. Jazykové štítky vycházejí ze stop dostupných pro konkrétní verzi videa. Pro film, seriál nebo jednotlivou epizodu aplikace použije český popis z ověřeného profilu ČSFD, pokud je dosavadní popis prázdný nebo zřetelně anglický. Plakáty s ověřeným skóre mohou dostat malý štítek vlevo nahoře.

Zdroj obsahuje samostatné moduly pro ověření seriálu, řady a konkrétní epizody. Hodnocení rodičovské položky se na epizodu nepřenáší. Dílčí skóre má vzniknout až po potvrzení totožnosti konkrétní položky.

## Požadavky

- Linux s Dockerem a běžícím kontejnerem jménem `plex`. Docker musí zpřístupnit lokální zásuvku a Plex potřebuje zapisovatelný svazek `/config`.
- Python 3.12 nebo novější, `curl`, MKVToolNix pro Matrosku a volitelně `ffprobe` pro další formáty.
- Práva k lokálnímu Dockeru, jeho síťovému jmennému prostoru a čtení ověřených umístění médií. Jednotky systemd obsluhuje správce systému.

## Místní konfigurace

Zkopírujte [config.example.json](config.example.json) do `config.json`. Do pole `libraries` přidejte knihovny, které smí automatizace zpracovat. Tento soubor patří pouze na váš host.

| Pole | Hodnota |
| --- | --- |
| `id` | Číselné ID videotéky z administrace Plexu, zapsané jako řetězec |
| `name` | Přesný název videotéky v Plexu |
| `type` | Plex typ `movie`, `show` nebo `clip` |
| `media_roots` | Seznam schválených absolutních cest **uvnitř kontejneru** |
| `ranking_title` | Volitelný název kolekce s žebříčkem |
| `sorted_collection_id`, `smart_collection_id` | Volitelná ID předem vytvořených spravovaných kolekcí |

Původní popisy a stav kontrol se ukládají do soukromého stavového adresáře hostitele. Přihlášení vlastníka si služba načte z lokálního `Preferences.xml` Plexu. Na ČSFD se kontrolují konkrétní veřejné profily a veřejný katalog Wikidata se stahuje samostatně. Při nesouladu identity nebo odmítnutí veřejné služby se daná kontrola odloží.

## Instalace a aktualizace na Raspberry Pi 5 s OMV8

Spouštějte příkazy z adresáře důvěryhodného zdrojového balíčku na Raspberry Pi.
Zvolte jednoznačné označení verze, například `2026.12.22-r1`.
Při změně obsahu použijte nové označení.

```bash
sudo bash deploy/install.sh --check 2026.12.22-r1 "$PWD"
sudo bash deploy/install.sh --apply 2026.12.22-r1 "$PWD"
sudo bash deploy/install.sh --status
```

Kontrola připraví kopii balíčku v dočasném adresáři. Ověří kontrolní součty
SHA-256, úplnost souborů, syntaxi Pythonu a shellu, importy hlavních modulů,
existující konfiguraci a jednotky systemd. Pokud balíček obsahuje štítky, kontrola
přečte a dekóduje všech 1 001 PNG, od `0.png` do `1000.png`. Pokud ve zdroji
adresář `score-badges` chybí, instalátor použije úplnou sadu z aktivní verze,
pokud je k dispozici. Čerstvá instalace může fungovat bez štítků.
Pro kontrolu PNG použijte na Debianu balíček `python3-pil`. K ověření nápisů
a čísel na obrázcích slouží zdrojové generátory štítků.

Aplikace se uloží do `/usr/local/lib/plex-csfd-cz/releases/<verze>`. Odkaz
`current` určuje aktivní verzi. Instalátor při přepnutí drží stejný zámek
jako automatizace. Pokud je zámek obsazený déle než 30 sekund, instalaci lze
zopakovat po skončení běhu. Úpravy spravovaných jednotek v
`/etc/systemd/system` instalátor ohlásí před přepnutím.

Konfigurace, indexy, seedy a stav automatizace zůstávají v
`/var/lib/plex-csfd-cz`. Existující `venv` a dřívější soubory překladače v kořenovém adresáři
aplikace se zachovají. U **první instalace** nastavte konfiguraci a
nejprve spusťte kontrolní režim:

```bash
sudo install -m 0600 config.json /var/lib/plex-csfd-cz/config.json
sudo flock -n /var/lib/plex-csfd-cz/run.lock \
  /usr/bin/python3 -B /usr/local/lib/plex-csfd-cz/refresh-index.py
sudo /usr/local/lib/plex-csfd-cz/run-automation watch
```

Obnovení indexu kontaktuje Wikidata. Kontrolní režim `watch` může číst data
z místního Plexu. Pro testy bez Plexu a bez sítě použijte postup níže.
Časovače u první instalace zapněte po kontrole konfigurace:

```bash
sudo systemctl enable --now plex-csfd-cz-{watch,evening,weekly}.timer
systemctl list-timers 'plex-csfd-cz*'
sudo journalctl -u 'plex-csfd-cz@*' -n 40 --no-pager
```

Časovače běží každých deset minut, ve 21:00 a v neděli ve 22:00 v časové zóně
Europe/Prague. Aktualizace a návrat načtou jednotky přes `daemon-reload`.
Zapnutí časovačů při první instalaci je samostatný krok.

### Přenos po SSH

Na odesílajícím počítači použijte Python 3.12 nebo novější. Pro balíčky se štítky
potřebuje také Pillow. SSH musí znát klíč hostitele a uživatel na cílovém
hostu musí mít oprávnění ke spuštění instalátoru přes `sudo -n`.

```bash
bash deploy/send-bundle.sh --check SSH_HOST 2026.12.22-r1
bash deploy/send-bundle.sh --apply SSH_HOST 2026.12.22-r1
```

Výchozí režim je `--check`. Odesílá se ověřený seznam aplikačních souborů
a volitelné PNG. Lokální konfigurace, seedy, indexy, diagnostika a prostředí
překladače zůstávají na svých hostitelích. Kontrolní součty ověřují shodu
s vytvořeným balíčkem. Původ balíčku vychází z důvěryhodné lokální kopie
a ověřeného SSH spojení.

### Návrat a obnova přerušené aktualizace

```bash
sudo bash deploy/install.sh --status
sudo bash deploy/install.sh --rollback 2026.12.22-r1
sudo bash deploy/install.sh --rollback legacy
sudo bash deploy/install.sh --recover
```

Návrat se provádí na konkrétní uloženou verzi. `legacy` je původní instalace
bez adresáře verzí, pokud z ní byl proveden přechod. Při chybě během přepnutí
se instalátor pokusí obnovit aktivní verzi, jednotky i spouštěcí soubory.
Po výpadku napájení či násilném ukončení zobrazí `--status` informaci o
rozpracované změně. Po odstranění příčiny spusťte `--recover`. Příkazy lze
spustit ze zdrojového adresáře i z uložené verze pod `releases/<verze>/deploy`.
Dokončené změny metadat v Plexu i soubory stavu zůstávají při návratu zachovány.
Starší instalační verze se uchovávají v adresáři `releases`.

### Volitelná příprava štítků na plakáty

Zdroj generátoru používá macOS a Swift. Vygenerované PNG uložte do místního adresáře `score-badges` ještě před instalací balíčku. Na hostiteli je potom vykreslí Plex Transcoder do nativního JPEG.

```bash
mkdir -p score-badges
swift tools/generate_badges.swift score-badges
```

## Validace

Na testovacím Linuxu nebo na Raspberry Pi 5 s OMV8 spusťte ze zdrojového
adresáře následující příkazy pod běžným uživatelem:

```bash
python3 -B -m unittest discover -s tests -v
for script in deploy/install.sh deploy/send-bundle.sh translator_install.sh; do
    bash -n "$script" || exit
done
sh -n deploy/run-automation
```

Testy instalátoru používají dočasné adresáře, syntetická data a simulované
volání `daemon-reload`. Kontrolu jednotek provádí skutečný `systemd-analyze`.
Pro testy celých sad PNG je potřeba Pillow. Testy lze spustit bez Plexu, SSH
a přístupu k médiím.

Na cílovém Linuxu po schválené instalaci lze ověřit jednotky a termíny:

```bash
systemd-analyze verify --recursive-errors=no /etc/systemd/system/plex-csfd-cz@.service \
  /etc/systemd/system/plex-csfd-cz-{watch,evening,weekly}.timer
systemd-analyze calendar 'Sun *-*-* 22:00:00 Europe/Prague'
```

## Seriály, jednotlivé díly a plakáty

Do místní konfigurace přidejte seriálovou videotéku jako `show`. Playlisty, pořady,
řady a díly mají samostatnou identitu. Skóre z přehledu epizod se ukládá i s desetinným
místem. Epizody bez spolehlivého přiřazení si ponechají své dosavadní údaje.

Denní a týdenní běh obslouží všechny nakonfigurované videotéky. Anglický
popis se nahradí českým textem z ČSFD, když se podaří jednoznačně ověřit
položku i jazyk zdroje. Při chybějícím či nejednoznačném popisu zůstane
anglický text. U dílu se použije pouze popis jeho vlastního profilu. Pro
řady a klipy se ponechávají jejich stávající texty. Automatický překlad je
vypnutý. Dříve uložené české popisy včetně překladů se zpětně nepřepisují.

Pro plakáty vytvořte před instalací sadu vlastních textových značek. Na Debianu
lze použít Pillow a font DejaVu Sans z balíčků systému:

```sh
python3 tools/make_badges.py score-badges
```

Alternativou je Swift generátor v adresáři `tools`. Převodník Plexu vloží značku
vlevo nahoře. Služba ukládá identifikátory a kontrolní součty, původní obrazové
soubory v pracovním adresáři trvale neukládá. Když nelze bezpečně určit podklad
nebo ověřit nový obrázek, zobrazí se hlášení v logu služby.
