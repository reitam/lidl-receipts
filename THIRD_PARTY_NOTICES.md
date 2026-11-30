# Harmadik féltől származó komponensek

Ez a projekt az alábbi nyílt forráskódú csomagokat használja futásidőben.
A teljes licencszövegek a csomagokban, illetve azok forrásrepóiban találhatók.

| Komponens | Licenc |
|---|---|
| [requests](https://requests.readthedocs.io/) | Apache-2.0 |
| [Playwright (Python)](https://playwright.dev/python/) | Apache-2.0 |
| [qrcode](https://github.com/lincolnloop/python-qrcode) | BSD |
| [python-barcode](https://github.com/WhyNotHugo/python-barcode) | MIT |
| [openpyxl](https://openpyxl.readthedocs.io/) | MIT |
| [FastAPI](https://fastapi.tiangolo.com/) | MIT |
| [Uvicorn](https://www.uvicorn.org/) | BSD-3-Clause |
| [Jinja2](https://jinja.palletsprojects.com/) | BSD-3-Clause |
| [python-multipart](https://github.com/Kludex/python-multipart) | Apache-2.0 |
| [Pillow](https://python-pillow.org/) | MIT-CMU |
| [httpx](https://www.python-httpx.org/) (csak tesztekhez) | BSD-3-Clause |
| [Python](https://www.python.org/) | PSF-2.0 |

A Docker image ezeken felül tartalmazza (a böngészős bejelentkezés
csomagjai csak `INSTALL_LIVE_LOGIN=1` build esetén):

- **Chromium** (Playwright és Debian csomag) – BSD-3-Clause és további nyílt
  forráskódú licencek; a részletes lista a Chromium forrásfájában található.
- **Google Chrome stable** (opcionális, a Docker build a Google-től tölti le a
  böngészős bejelentkezéshez) – a Google Chrome Felhasználási Feltételei
  szerint; a repó nem tartalmazza a binárist, és `INSTALL_GOOGLE_CHROME=0`
  build argumentummal kihagyható.
- **Xvfb** – MIT/X11 licenc.
- **x11vnc** – GPL-2.0-or-later.
- **noVNC** – MPL-2.0.
- **websockify** – LGPL-3.0.
- **openbox** – GPL-2.0-or-later.
- **Liberation fonts** – SIL Open Font License 1.1.
- **DejaVu fonts** – Bitstream Vera Fonts License.
- Debian alapú rendszerkomponensek – a Debian licencei szerint.

A Lidl, a Lidl Plus és a hozzájuk tartozó logók a Lidl védjegyei. Ez a
projekt nem áll kapcsolatban a Lidllel, és nem a Lidl hivatalos eszköze.
