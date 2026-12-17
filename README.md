# Plex ČSFD CZ

Původní verzi vytvořil Martin Maule. Zdrojový kód je dostupný pod [licencí MIT](LICENSE). [Profil autora na GitHubu](https://github.com/maulemartin)

Plex ČSFD CZ je samostatná aplikace pro Docker Plex na Raspberry Pi nebo Debianu. Potvrzené skóre ČSFD zapisuje do záhlaví popisu a udržuje žebříčky a filtr 80 %. Jazykové štítky vycházejí ze stop dostupných pro konkrétní verzi videa. Při ověřené české synopsi lze původní anglický popis přeložit lokálním modelem. Plakáty s ověřeným skóre mohou dostat malý štítek vlevo nahoře.

Zdroj obsahuje samostatné moduly pro ověření seriálu, řady a konkrétní epizody. Hodnocení rodičovské položky se na epizodu nepřenáší. Dílčí skóre má vzniknout až po potvrzení totožnosti konkrétní položky.

## Požadavky

- Linux s Dockerem a běžícím kontejnerem jménem `plex`. Docker musí zpřístupnit lokální zásuvku a Plex potřebuje zapisovatelný svazek `/config`.
- Python 3.12 nebo novější, `curl`, MKVToolNix pro Matrosku a volitelně `ffprobe` pro další formáty.
- Práva k lokálnímu Dockeru, jeho síťovému jmennému prostoru a čtení ověřených umístění médií. Jednotky systemd obsluhuje správce systému.
- Pro místní překlad je připravený instalační postup pro Linux ARM64 s Pythonem 3.13 a podporou `venv`.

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

## Instalace na hostiteli

Připravte místní nastavení. Na hostiteli spouštějte instalační příkazy z adresáře projektu.

```bash
sudo bash deploy/install.sh "$PWD"
sudo install -m 0600 config.json /var/lib/plex-csfd-cz/config.json
sudo flock -n /var/lib/plex-csfd-cz/run.lock \
  /usr/bin/python3 /usr/local/lib/plex-csfd-cz/refresh-index.py
sudo /usr/local/lib/plex-csfd-cz/run-automation watch
```

Poslední příkaz je zkušební kontrola. Po kontrole seznamu plánovaných položek můžete zapnout časovače.

```bash
sudo systemctl enable --now plex-csfd-cz-{watch,evening,weekly}.timer
systemctl list-timers 'plex-csfd-cz*'
sudo journalctl -u 'plex-csfd-cz@*' -n 40 --no-pager
```

Časovače mají vlastní zámek a spouštějí se každých deset minut, ve 21:00 a v neděli ve 22:00 v časové zóně Europe/Prague. Přenos pouze instalačního balíčku na vlastní ověřený SSH host obstará `bash deploy/send-bundle.sh SSH_HOST`.

### Volitelný místní překlad

```bash
cd /usr/local/lib/plex-csfd-cz
sudo bash translator_install.sh /usr/local/lib/plex-csfd-cz/translation
```

Instalátor stáhne model Argos a ověří jeho kontrolní součet. Překlad pak běží lokálně. [Modelový katalog Argos](https://github.com/argosopentech/argospm-index)

### Volitelná příprava štítků na plakáty

Zdroj generátoru používá macOS a Swift. Vygenerované PNG uložte do místního adresáře `score-badges` ještě před instalací balíčku. Na hostiteli je potom vykreslí Plex Transcoder do nativního JPEG.

```bash
mkdir -p score-badges
swift tools/generate_badges.swift score-badges
```

## Validace

Testy pracují jen s umělými metadaty a lokálními funkcemi. Nevyžadují Plex, síť ani knihovnu médií.

```bash
python3 -B -m unittest discover -s tests -v
bash -n deploy/install.sh deploy/send-bundle.sh translator_install.sh
sh -n deploy/run-automation
```

Na cílovém Linuxu po instalaci ověřte jednotky a termíny.

```bash
systemd-analyze verify /etc/systemd/system/plex-csfd-cz-{watch,evening,weekly}.timer
systemd-analyze calendar 'Sun *-*-* 22:00:00 Europe/Prague'
```

## Seriály, jednotlivé díly a plakáty

Do místní konfigurace přidejte seriálovou videotéku jako `show`. Playlisty, pořady,
řady a díly mají samostatnou identitu. Skóre z přehledu epizod se ukládá i s desetinným
místem. Epizody bez spolehlivého přiřazení si ponechají své dosavadní údaje.

Denní a týdenní běh obslouží všechny nakonfigurované videotéky. Chybějící popisy
lze prověřit v jednotlivých veřejných profilech nástrojem `collect_episode_synopses.py`.
České znění takto dohledaného děje zkontrolujte před zápisem. Již existující čistě
anglické popisy může přeložit místní překladač.

Pro plakáty vytvořte před instalací sadu vlastních textových značek. Na Debianu
lze použít Pillow a font DejaVu Sans z balíčků systému:

```sh
python3 tools/make_badges.py score-badges
```

Alternativou je Swift generátor v adresáři `tools`. Převodník Plexu vloží značku
vlevo nahoře. Služba ukládá identifikátory a kontrolní součty, původní obrazové
soubory v pracovním adresáři trvale neukládá. Když nelze bezpečně určit podklad
nebo ověřit nový obrázek, zobrazí se hlášení v logu služby.
