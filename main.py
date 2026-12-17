import asyncio
import re
import subprocess
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

import ai_processor
import database
import eat
import eat_db
import health
import health_db
import task
import task_db
import push
from auth import get_current_user, require_admin, user_from_token, delete_firebase_user

database.init_db()

# Nowa sekcja NIE MOŻE przewrócić finansów. Gdyby założenie tabel jedzenia się
# nie powiodło, aplikacja ma wstać bez tego modułu i powiedzieć o tym w logu —
# a nie odmówić startu całości.
try:
    eat_db.init_eat_db()
    _EAT_OK = True
except Exception as _e:
    print(f"[eat] NIE zalozono tabel, sekcja jedzenia bedzie niedostepna: {_e!r}")
    _EAT_OK = False

try:
    health_db.init_health_db()
    _HEALTH_OK = True
except Exception as _e:
    print(f"[health] NIE zalozono tabel, sekcja zdrowia bedzie niedostepna: {_e!r}")
    _HEALTH_OK = False

task_db.init_task_db()

# Asystent (pilotaż): ani błąd importu, ani migracji nie może przewrócić apki —
# dlatego import jest TUTAJ, w try, a nie na górze pliku. Po init_db, bo
# asystent_log ma klucze obce do users i households.
try:
    import asystent
    import asystent_db
    asystent_db.init_asystent_db()
    _ASYSTENT_OK = True
except Exception as _e:
    print(f"[asystent] NIE uruchomiono asystenta: {_e!r}")
    _ASYSTENT_OK = False

app = FastAPI(title="Budżet domowy")


# Spis stanu konta jest punktem odniesienia, a jego korekta zależy od
# wszystkich wpisów sprzed spisu. Zapisów wydatków, wpływów i przelewów jest
# w apce kilkanaście dróg (formularz, asystent, import, cykliczne...), więc
# zamiast pilnować każdej z osobna przeliczamy korekty po KAŻDYM udanym
# zapisie. Bez spisów w gospodarstwie to jedno zapytanie.
_BEZ_PRZELICZANIA_KOREKT = ("/api/health", "/api/eat", "/api/task")


@app.middleware("http")
async def _przelicz_korekty_po_zapisie(request: Request, call_next):
    odpowiedz = await call_next(request)
    if (request.method in ("POST", "PUT", "PATCH", "DELETE")
            and request.url.path.startswith("/api/")
            and not request.url.path.startswith(_BEZ_PRZELICZANIA_KOREKT)
            and odpowiedz.status_code < 400):
        hid = getattr(request.state, "household_id", None)
        if hid:
            try:
                await run_in_threadpool(database.przelicz_korekty, hid)
            except Exception as e:  # zapis już się udał — nie psujemy odpowiedzi
                print(f"[korekty] przeliczenie nie powiodło się: {e!r}")
    return odpowiedz

# Sekcja wiem.eat mieszka we własnym routerze — nowe dziedziny NIE dokładają
# się już do tego pliku.
if _EAT_OK:
    app.include_router(eat.router)

if _HEALTH_OK:
    app.include_router(health.router)

app.include_router(task.router)

if _ASYSTENT_OK:
    app.include_router(asystent.router)

try:
    _BUILD = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
except Exception:
    import time; _BUILD = str(int(time.time()))

_scheduler = None


@app.on_event("startup")
def _start_scheduler():
    """Auto-raport miesięczny: ostatni dzień miesiąca o 18:00 (Europe/Warsaw).
    Defensywnie — brak APScheduler / błąd startu nie może wywalić aplikacji."""
    global _scheduler
    try:
        from zoneinfo import ZoneInfo
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        import auto_raport

        _scheduler = BackgroundScheduler(timezone=ZoneInfo("Europe/Warsaw"))
        _scheduler.add_job(
            auto_raport.uruchom_auto_raporty,
            CronTrigger(day="last", hour=18, minute=0, timezone=ZoneInfo("Europe/Warsaw")),
            id="auto_raport_miesieczny", replace_existing=True, misfire_grace_time=3600,
        )
        _scheduler.add_job(
            lambda: print(f"[scheduler] purge gospodarstw: usunieto {database.purge_gospodarstwa(30)}"),
            CronTrigger(hour=3, minute=30, timezone=ZoneInfo("Europe/Warsaw")),
            id="purge_gospodarstw", replace_existing=True, misfire_grace_time=3600,
        )
        # Przypomnienia push. misfire_grace_time celowo krótki (30 min): jeśli
        # instancja spała i zadanie odpali o 14:00, „przypomnienie na dziś rano"
        # traci sens — lepiej opuścić dzień niż zaskoczyć powiadomieniem po czasie.
        _scheduler.add_job(
            push.wyslij_przypomnienia_dzienne,
            CronTrigger(hour=9, minute=0, timezone=ZoneInfo("Europe/Warsaw")),
            id="push_przypomnienia", replace_existing=True, misfire_grace_time=1800,
        )
        _scheduler.add_job(
            lambda: print(f"[scheduler] sprzatanie dziennika push: usunieto {database.sprzataj_push_wyslane(90)}"),
            CronTrigger(hour=3, minute=40, timezone=ZoneInfo("Europe/Warsaw")),
            id="push_sprzatanie", replace_existing=True, misfire_grace_time=3600,
        )
        # Przypomnienia o zadaniach: tik co minutę, jedno powiadomienie per
        # zadanie (stan w przypomniano_at). misfire_grace_time krótki (2 min)
        # z tego samego powodu co wyżej — spóźnione przypomnienie o zadaniu na
        # konkretną godzinę traci sens.
        _scheduler.add_job(
            push.wyslij_przypomnienia_zadan,
            CronTrigger(minute="*", timezone=ZoneInfo("Europe/Warsaw")),
            id="task_przypomnienia", replace_existing=True, misfire_grace_time=120,
        )
        # Przegląd tygodnia w NIEDZIELĘ WIECZOREM, a nie w poniedziałek rano:
        # przychodzi wtedy, kiedy planuje się nadchodzący tydzień, a nie wtedy,
        # gdy już się w nim jest. Godzina łaski jest tu długa (6 h) — to
        # podsumowanie, więc spóźnione dalej ma sens, w przeciwieństwie do
        # przypomnienia na konkretną godzinę.
        _scheduler.add_job(
            push.wyslij_przeglad_tygodnia,
            CronTrigger(day_of_week="sun", hour=18, minute=0,
                        timezone=ZoneInfo("Europe/Warsaw")),
            id="task_przeglad", replace_existing=True, misfire_grace_time=21600,
        )
        if _ASYSTENT_OK:
            _scheduler.add_job(
                lambda: print(f"[scheduler] sprzatanie dziennika asystenta: usunieto {asystent_db.sprzataj(90)}"),
                CronTrigger(hour=3, minute=50, timezone=ZoneInfo("Europe/Warsaw")),
                id="asystent_sprzatanie", replace_existing=True, misfire_grace_time=3600,
            )
        _scheduler.start()
        print("[scheduler] przeglad tygodnia: niedziela 18:00 Europe/Warsaw")
        print("[scheduler] auto-raport zaplanowany: ostatni dzień miesiąca 18:00 Europe/Warsaw")
        print("[scheduler] purge osieroconych gospodarstw: codziennie 3:30 Europe/Warsaw")
        print(f"[scheduler] przypomnienia push: codziennie 9:00 Europe/Warsaw "
              f"(klucze VAPID: {'sa' if push.skonfigurowane() else 'BRAK ' + str(push.czego_brakuje()) + ' — push spi'})")
    except Exception as e:
        print(f"[scheduler] NIE uruchomiono auto-raportu: {e!r}")


@app.on_event("shutdown")
def _stop_scheduler():
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass


UPLOADS_DIR = Path(__file__).parent / "uploads"
UPLOADS_DIR.mkdir(exist_ok=True)

STATIC_DIR = Path(__file__).parent / "static"


class CachedStaticFiles(StaticFiles):
    """Statyki z długim cache: JS/CSS mają w HTML ?v=<hash-commita> (cache-busting
    per deploy), więc mogą być immutable; reszta (ikony, manifest) — 1h."""
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            if path.endswith((".js", ".css")):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"
        return response


app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")


# Wybór motywu musi zadziałać PRZED pierwszym malowaniem, inaczej przy ciemnym
# ustawieniu mignie jasne tło. Wstrzykujemy w jednym miejscu, bo wszystkie strony
# aplikacji idą przez _html().
_MOTYW_BOOT = (
    "<script>(function(){try{var m=localStorage.getItem('motyw');"
    "if(m==='ciemny')document.documentElement.setAttribute('data-theme','dark');"
    "else if(m==='jasny')document.documentElement.setAttribute('data-theme','light');"
    "}catch(e){}})();</script>"
)


# Które strony należą do którego modułu — potrzebne, żeby ustawić kolor akcentu
# JUŻ W ODPOWIEDZI SERWERA. Robienie tego w JS dałoby mignięcie koralem przed
# przemalowaniem na zielono.
_STRONY_MODULU = {"eat.html": "eat", "przepisy.html": "eat", "statystyki.html": "eat",
                  "produkty.html": "eat",
                  "health.html": "health", "waga.html": "health", "task.html": "task",
                  "task-plan.html": "task"}
# Strony finansów celowo BEZ wpisu: ich paleta jest wartością domyślną w :root,
# więc każda strona spoza modułów (admin, profil) dostaje akcent finansów.


def _html(filename: str) -> HTMLResponse:
    content = (STATIC_DIR / filename).read_text(encoding="utf-8")
    content = re.sub(r'(/static/[^"\']*?\.(?:js|css))(\?v=[^"\']*)?', rf'\1?v={_BUILD}', content)
    content = content.replace("</head>", _MOTYW_BOOT + "</head>", 1)
    modul = _STRONY_MODULU.get(filename)
    if modul:
        content = content.replace("<html ", f'<html data-modul="{modul}" ', 1)
    return HTMLResponse(content=content, headers={"Cache-Control": "no-store"})


@app.get("/sw.js")
def service_worker():
    """Service worker MUSI być serwowany z katalogu głównego — z /static jego
    zasięg obejmowałby tylko ten katalog. Przy okazji podmieniamy __BUILD__ na
    hasz commita, więc plik zmienia się przy każdym deployu i przeglądarka
    wykrywa aktualizację. no-cache, żeby sama trasa nie zawisła w cache."""
    from fastapi.responses import Response
    content = (STATIC_DIR / "sw.js").read_text(encoding="utf-8").replace("__BUILD__", _BUILD)
    return Response(
        content=content,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/")
def root():
    return _html("index.html")


@app.get("/upload")
def upload_page():
    return _html("upload.html")


@app.get("/analiza")
def analiza_page():
    return _html("analiza.html")


@app.get("/login")
def login_page():
    return _html("login.html")


@app.get("/onboarding")
def onboarding_page():
    return _html("onboarding.html")


@app.get("/admin")
def admin_page():
    return _html("admin.html")


@app.get("/konta")
def konta_page():
    return _html("konta.html")


@app.get("/wplywy")
def wplywy_page():
    return _html("wplywy.html")


@app.get("/cele")
def cele_page():
    return _html("cele.html")


@app.get("/eat")
def eat_page():
    return _html("eat.html")


@app.get("/przepisy")
def przepisy_page():
    return _html("przepisy.html")


@app.get("/statystyki")
def statystyki_page():
    return _html("statystyki.html")


@app.get("/produkty")
def produkty_page():
    """Baza produktów gospodarstwa — przegląd i dokładanie tego, czego żadna
    baza nie zna."""
    return _html("produkty.html")


@app.get("/skaner")
def skaner_page():
    """Dawna zakładka „Sprawdź produkt". Skanowanie kodu razem z ocenami
    przeniosło się na stronę Produktów: dwa skanery w jednym module znaczyły,
    że przed zeskanowaniem trzeba wiedzieć, czy się TYLKO sprawdza, czy dodaje.
    Adres zostaje, żeby stare skróty i zakładki nie prowadziły donikąd."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/produkty", status_code=308)


@app.get("/health")
def health_page():
    return _html("health.html")


@app.get("/waga")
def waga_page():
    """Masa ciała — osobna strona, bo to jedyny pomiar wpisywany codziennie.

    Na osi czasu health mieszałaby się z dokumentami, a przebieg parametru jest
    wspólny dla wyników z laboratorium i nie ma gdzie pokazać celu ani tempa."""
    return _html("waga.html")


@app.get("/task")
def task_page():
    return _html("task.html")


@app.get("/projekty")
def task_projekty_page():
    """Przedsięwzięcia — ta sama strona, inny widok.

    Kafle projektów siedziały wcześniej NAD listą zadań i spychały ją w dół
    przy każdym wejściu. A przedsięwzięcia przegląda się w zupełnie innym
    momencie niż „co mam dziś do zrobienia", więc mają własny adres.
    """
    return _html("task.html")


@app.get("/plan")
def task_plan_page():
    """Wykres Gantta — ta sama strona, inny widok.

    Osobny adres, a nie zakładka wśród filtrów listy: plan nie jest „zakresem"
    jak „Dziś" czy „Zrobione", tylko innym sposobem patrzenia na te same
    zadania. Dzięki temu wchodzi się w niego wprost z paska nawigacji i da się
    go zapisać w zakładkach przeglądarki.
    """
    return _html("task.html")


@app.get("/wydarzenia")
def task_wydarzenia_page():
    """Wydarzenia (dentysta, urodziny) — ta sama strona, inny widok. Osobna
    zakładka, żeby lista zadań została listą rzeczy do zrobienia."""
    return _html("task.html")


@app.get("/kalendarz")
def task_kalendarz_page():
    """Kalendarz zadań (dzień / tydzień / miesiąc) — ta sama strona, inny widok,
    jak Plan i Projekty."""
    return _html("task.html")


@app.get("/kategorie")
def kategorie_page():
    return _html("kategorie.html")


@app.get("/powiadomienia")
def powiadomienia_page():
    return _html("powiadomienia.html")


@app.get("/lista")
def lista_page():
    return _html("lista.html")


# --- Wspólna lista zakupów: zapisy przez REST (niezawodne), push zmian przez WebSocket ---

class _ListaManager:
    """Trzyma otwarte połączenia WS pogrupowane per gospodarstwo i rozsyła
    do nich pełny stan listy po każdej zmianie. Zakłada pojedynczy worker
    uvicorna (tak jak deploy na Railway) — stan połączeń jest w pamięci procesu."""
    def __init__(self):
        self.conns: dict[int, set[WebSocket]] = {}

    async def connect(self, hid: int, ws: WebSocket):
        await ws.accept()
        self.conns.setdefault(hid, set()).add(ws)

    def disconnect(self, hid: int, ws: WebSocket):
        s = self.conns.get(hid)
        if s:
            s.discard(ws)

    async def broadcast(self, hid: int, payload: dict):
        for ws in list(self.conns.get(hid, ())):
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(hid, ws)


_lista_mgr = _ListaManager()


async def _broadcast_lista(hid: int):
    listy = await run_in_threadpool(database.get_stan_list, hid)
    await _lista_mgr.broadcast(hid, {"typ": "stan", "listy": listy})


# ── powiadomienie o dopisaniu do listy zakupów ──────────────────────────────
# Dopisanie trzech rzeczy pod rząd to jedno zdarzenie, nie trzy. Zbieramy je
# przez chwilę ciszy i wysyłamy JEDNO powiadomienie — inaczej push o liście
# byłby serią, a to najszybsza droga do wyłączenia powiadomień na zawsze.
# Bufor jest w pamięci procesu, tak samo jak połączenia WebSocketa powyżej
# (Railway = jeden worker; przy wielu trzeba by tego samego pub/sub co dla WS).

_LISTA_PUSH_ZWLOKA = 45          # sekund ciszy przed wysłaniem
_lista_push_bufor: dict[int, dict] = {}


async def _lista_push_po_zwloce(hid: int):
    try:
        await asyncio.sleep(_LISTA_PUSH_ZWLOKA)
    except asyncio.CancelledError:
        return                    # doszła kolejna pozycja — wysyła nowsze zadanie
    dane = _lista_push_bufor.pop(hid, None)
    if not dane or not dane["pozycje"]:
        return
    nazwy = dane["pozycje"]
    widoczne = ", ".join(nazwy[:3])
    if len(nazwy) > 3:
        widoczne += f" i {len(nazwy) - 3} więcej"
    autorzy = ", ".join(sorted(dane["autorzy"]))
    try:
        await run_in_threadpool(
            push.wyslij_do_gospodarstwa, hid,
            f"Nowe na liście: {dane['lista']}",
            f"{widoczne} · {autorzy}",
            "/lista", f"lista:{hid}", dane["autorzy_id"], "lista",
        )
    except Exception as e:
        print(f"[push] lista gosp {hid}: BŁĄD — {e!r}")


def _lista_push_zbierz(hid: int, lista_nazwa: str, pozycja: str, autor: str | None, autor_id: int):
    wpis = _lista_push_bufor.get(hid)
    if wpis is None:
        wpis = _lista_push_bufor[hid] = {
            "pozycje": [], "autorzy": set(), "autorzy_id": set(),
            "lista": lista_nazwa, "zadanie": None,
        }
    wpis["pozycje"].append(pozycja)
    wpis["autorzy"].add(autor or "ktoś z domu")
    wpis["autorzy_id"].add(autor_id)
    wpis["lista"] = lista_nazwa
    if wpis["zadanie"]:
        wpis["zadanie"].cancel()
    wpis["zadanie"] = asyncio.create_task(_lista_push_po_zwloce(hid))


@app.websocket("/ws/lista")
async def ws_lista(websocket: WebSocket, token: str = ""):
    user = await run_in_threadpool(user_from_token, token)
    if not user or not user.get("household_id"):
        await websocket.close(code=1008)
        return
    hid = user["household_id"]
    await _lista_mgr.connect(hid, websocket)
    try:
        listy = await run_in_threadpool(database.get_stan_list, hid)
        await websocket.send_json({"typ": "stan", "listy": listy})
        while True:
            # klient wysyła okresowy "ping" dla utrzymania łącza — treść ignorujemy
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _lista_mgr.disconnect(hid, websocket)


def _wymagaj_hid(current_user: dict) -> int:
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    return hid


# --- Listy (nagłówki) ---

@app.get("/api/listy")
def listy_get(current_user: dict = Depends(get_current_user)):
    if not current_user["household_id"]:
        return []
    return database.get_stan_list(current_user["household_id"])


@app.post("/api/listy", status_code=201)
async def listy_create(body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    nazwa = (body.get("nazwa") or "").strip()
    if not nazwa:
        raise HTTPException(400, "Pusta nazwa")
    lista = await run_in_threadpool(database.create_lista, hid, nazwa[:60])
    await _broadcast_lista(hid)
    return lista


@app.patch("/api/listy/{lista_id}")
async def listy_update(lista_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    if "nazwa" in body:
        nazwa = (body.get("nazwa") or "").strip()
        if not nazwa:
            raise HTTPException(400, "Pusta nazwa")
        ok = await run_in_threadpool(database.rename_lista, lista_id, hid, nazwa[:60])
        if not ok:
            raise HTTPException(404, "Nie znaleziono")
    if "status" in body:
        ok = await run_in_threadpool(database.set_lista_status, lista_id, hid, body.get("status"))
        if not ok:
            raise HTTPException(400, "Nieprawidłowy status lub lista")
    await _broadcast_lista(hid)
    return {"ok": True}


@app.delete("/api/listy/{lista_id}")
async def listy_delete(lista_id: int, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    ok = await run_in_threadpool(database.delete_lista, lista_id, hid)
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    await _broadcast_lista(hid)
    return {"ok": True}


# --- Pozycje w obrębie listy ---

@app.post("/api/listy/{lista_id}/pozycje", status_code=201)
async def pozycja_add(lista_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    nazwa = (body.get("nazwa") or "").strip()
    if not nazwa:
        raise HTTPException(400, "Pusta nazwa")
    item = await run_in_threadpool(database.add_pozycja_listy, hid, lista_id, nazwa[:200], current_user["display_name"])
    if item is None:
        raise HTTPException(404, "Nie znaleziono listy")
    await _broadcast_lista(hid)
    _lista_push_zbierz(hid, item.get("lista_nazwa") or "Zakupy", item["nazwa"],
                       current_user["display_name"], current_user["user_id"])
    return item


@app.post("/api/listy/{lista_id}/kolejnosc")
async def pozycja_reorder(lista_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    try:
        ids = [int(x) for x in (body.get("ids") or [])]
    except (TypeError, ValueError):
        raise HTTPException(400, "Nieprawidłowa lista id")
    await run_in_threadpool(database.reorder_lista, hid, lista_id, ids)
    await _broadcast_lista(hid)
    return {"ok": True}


@app.post("/api/listy/{lista_id}/wyczysc-kupione")
async def pozycja_clear(lista_id: int, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    n = await run_in_threadpool(database.clear_kupione_listy, hid, lista_id)
    await _broadcast_lista(hid)
    return {"usuniete": n}


@app.post("/api/listy/{lista_id}/poukladaj")
async def lista_poukladaj(lista_id: int, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    wynik = await run_in_threadpool(database.uloz_liste_wg_dzialow, hid, lista_id)
    await _broadcast_lista(hid)
    return wynik


# --- Auto-układanie listy wg nauczonej kolejności obchodu (bez AI) ---

@app.get("/api/sklepy")
def api_sklepy(current_user: dict = Depends(get_current_user)):
    if not current_user["household_id"]:
        return []
    return database.get_sklepy(current_user["household_id"])


@app.get("/api/kalibracja/produkty")
def kalibracja_produkty(sklep: str = "", current_user: dict = Depends(get_current_user)):
    if not current_user["household_id"]:
        return {"produkty": []}
    return {"produkty": database.top_produkty_kalibracja(current_user["household_id"], (sklep or "").strip() or None)}


@app.post("/api/kalibracja")
async def kalibracja_zapisz(body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    sklep = (body.get("sklep") or "").strip()
    nazwy = [str(x) for x in (body.get("nazwy") or []) if str(x).strip()]
    if not sklep or len(nazwy) < 2:
        raise HTTPException(400, "Podaj sklep i co najmniej 2 produkty")
    await run_in_threadpool(database.zapisz_kalibracje, hid, sklep, nazwy)
    return {"ok": True}


@app.post("/api/listy/{lista_id}/uloz")
async def lista_uloz(lista_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    sklep = (body.get("sklep") or "").strip()
    if not sklep:
        raise HTTPException(400, "Podaj sklep")
    ok = await run_in_threadpool(database.uloz_liste, hid, lista_id, sklep)
    await _broadcast_lista(hid)  # zapis sklepu na liście też ma dolecieć
    if not ok:
        return {"kalibracja_potrzebna": True, "sklep": sklep}
    return {"ok": True}


@app.patch("/api/pozycje/{item_id}")
async def pozycja_toggle(item_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    ok = await run_in_threadpool(database.set_pozycja_kupione, item_id, hid, bool(body.get("kupione")))
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    await _broadcast_lista(hid)
    return {"ok": True}


@app.delete("/api/pozycje/{item_id}")
async def pozycja_delete(item_id: int, current_user: dict = Depends(get_current_user)):
    hid = _wymagaj_hid(current_user)
    ok = await run_in_threadpool(database.delete_pozycja_listy, item_id, hid)
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    await _broadcast_lista(hid)
    return {"ok": True}


# --- Auth & Household routes ---

@app.get("/api/me")
def get_me(current_user: dict = Depends(get_current_user)):
    household = None
    if current_user["household_id"]:
        h = database.get_household(current_user["household_id"])
        if h:
            household = {"id": h["id"], "name": h["name"], "role": current_user["role"]}
    return {**current_user, "household": household,
            "samouczek": database.get_samouczek(current_user["user_id"]),
            "asystent": _ASYSTENT_OK and asystent.ma_dostep(current_user)}


@app.post("/api/me/samouczek")
def zaliczony_samouczek(current_user: dict = Depends(get_current_user)):
    database.set_samouczek(current_user["user_id"])
    return {"ok": True}


@app.patch("/api/me")
def update_me(body: dict, current_user: dict = Depends(get_current_user)):
    # Awatar da się zmienić bez ruszania pseudonimu i odwrotnie — okno profilu
    # zapisuje każde pole osobno, żeby wybór awatara nie wymagał kliknięcia „Zapisz".
    if "awatar" in body:
        try:
            numer = int(body["awatar"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Nieprawidłowy awatar")
        if not 0 <= numer <= 99:
            raise HTTPException(status_code=400, detail="Nieprawidłowy awatar")
        database.set_awatar(current_user["user_id"], numer)
        if "display_name" not in body:
            return {"ok": True}

    display_name = (body.get("display_name") or "").strip()
    if not display_name:
        raise HTTPException(status_code=400, detail="Podaj pseudonim")
    if len(display_name) > 30:
        raise HTTPException(status_code=400, detail="Pseudonim za długi (max 30 znaków)")
    old_name = current_user.get("display_name")
    database.update_user_display_name(current_user["user_id"], display_name)
    if old_name and old_name != display_name and current_user["household_id"]:
        database.rename_osoba_in_household(old_name, display_name, current_user["household_id"])
    return {"ok": True}


@app.delete("/api/me")
async def delete_me(current_user: dict = Depends(get_current_user)):
    """Użytkownik usuwa własne konto (login + członkostwo). Jego wydatki zostają
    w gospodarstwie — osoba zamienia się w „członka bez konta", więc dla pozostałych
    użytkowników nic nie znika."""
    hid = current_user["household_id"]
    nazwa = current_user.get("display_name")
    if hid and nazwa:
        await run_in_threadpool(database.konwertuj_na_wirtualnego, hid, nazwa)
    fuid = await run_in_threadpool(database.delete_user, current_user["user_id"])
    if fuid:
        await run_in_threadpool(delete_firebase_user, fuid)
    return {"ok": True}


@app.post("/api/me/leave-household")
async def leave_household(body: dict, current_user: dict = Depends(get_current_user)):
    """Wypisanie się z gospodarstwa. Konto zostaje — po wyjściu użytkownik trafia
    na /onboarding i może od razu założyć własne gospodarstwo na tym samym mailu.
    Gdy odchodzi ostatnia osoba, stare gospodarstwo dostaje 30 dni karencji;
    z `natychmiast: true` znika od razu i nieodwracalnie."""
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Nie należysz do żadnego gospodarstwa")
    natychmiast = bool(body.get("natychmiast"))
    wynik = await run_in_threadpool(
        database.leave_household, current_user["user_id"], hid, current_user.get("display_name")
    )
    if wynik["pozostalo"] < 0:
        raise HTTPException(status_code=404, detail="Nie należysz do tego gospodarstwa")
    if wynik["osierocone"]:
        if natychmiast:
            await run_in_threadpool(database.usun_gospodarstwo, hid)
        else:
            await run_in_threadpool(database.oznacz_gospodarstwo_do_usuniecia, hid)
    return {"ok": True, **wynik, "natychmiast": natychmiast}


@app.post("/api/household", status_code=201)
def create_household(body: dict, current_user: dict = Depends(get_current_user)):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Podaj nazwę gospodarstwa")
    if current_user["household_id"]:
        raise HTTPException(status_code=409, detail="Jesteś już w gospodarstwie")
    hid = database.create_household(name)
    database.add_member(current_user["user_id"], hid, role="owner")
    return {"household_id": hid}


@app.get("/api/household")
def get_household(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=404, detail="Nie należysz do żadnego gospodarstwa")
    h = database.get_household(hid)
    members = database.get_household_members(hid)
    virtual = database.get_virtual_members(hid)
    return {**h, "role": current_user["role"], "members": members, "virtual_members": virtual}


@app.post("/api/household/virtual-members", status_code=201)
def add_virtual_member(body: dict, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Podaj imię")
    if len(name) > 30:
        raise HTTPException(status_code=400, detail="Imię za długie")
    vm_id = database.add_virtual_member(hid, name)
    return {"id": vm_id, "name": name}


@app.delete("/api/household/virtual-members/{vm_id}")
def delete_virtual_member(vm_id: int, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    ok = database.delete_virtual_member(vm_id, hid)
    if not ok:
        raise HTTPException(status_code=404, detail="Nie znaleziono")
    return {"ok": True}


@app.post("/api/household/claim-virtual-member")
def claim_virtual_member(body: dict, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    vm_id = body.get("vm_id")
    display_name = (body.get("display_name") or "").strip()
    if not vm_id:
        raise HTTPException(status_code=400, detail="Podaj vm_id")
    ok = database.claim_virtual_member(vm_id, hid, current_user["user_id"], display_name)
    if not ok:
        raise HTTPException(status_code=404, detail="Nie znaleziono wirtualnego członka")
    return {"ok": True}


@app.post("/api/household/invite")
def create_invite(request: Request, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Najpierw utwórz gospodarstwo")
    code = database.create_invitation(hid, current_user["user_id"])
    base_url = str(request.base_url).rstrip("/")
    return {"link": f"{base_url}/join/{code}", "code": code}


@app.get("/join/{code}")
def join_page(code: str):
    return _html("join.html")


@app.post("/api/join/{code}")
def join_household(code: str, current_user: dict = Depends(get_current_user)):
    if current_user["household_id"]:
        return {"ok": True, "already_member": True}
    result = database.use_invitation(code)
    if not result:
        raise HTTPException(status_code=404, detail="Link wygasł lub jest nieprawidłowy")
    database.add_member(current_user["user_id"], result["household_id"], role="member")
    virtual = database.get_virtual_members(result["household_id"])
    return {"ok": True, "household_name": result["household_name"], "virtual_members": virtual}


@app.get("/api/admin/households")
def admin_list_households(admin: dict = Depends(require_admin)):
    return database.get_all_households()


@app.get("/api/admin/usage")
def admin_usage(admin: dict = Depends(require_admin)):
    return database.get_usage_stats()


@app.get("/api/admin/usage-moduly")
def admin_usage_moduly(admin: dict = Depends(require_admin)):
    """Koszty AI per moduł i per rodzaj wywołania — żeby dało się zobaczyć,
    ile kosztuje jedzenie osobno od finansów."""
    return database.get_usage_wg_modulu()


@app.get("/api/admin/usage-osoby")
def admin_usage_osoby(admin: dict = Depends(require_admin)):
    return database.get_usage_wg_uzytkownika()


@app.get("/api/admin/stats")
def admin_stats(admin: dict = Depends(require_admin)):
    return database.get_admin_stats()


_USTAWIENIA_PRZYPOMNIEN = {
    "przyp_reczne_dni": "7",    # ile dni przed terminem pojawia się przypomnienie o przelewie ręcznym
    "przyp_auto_dni": "3",      # ile dni przed obciążeniem automatycznym przypominać o środkach
    "przyp_zolte_dni": "3",     # od ilu dni do terminu poziom żółty
    "przyp_czerwone_dni": "1",  # od ilu dni do terminu poziom czerwony
}


@app.get("/api/admin/ustawienia")
def admin_get_ustawienia(admin: dict = Depends(require_admin)):
    return {k: int(database.get_ustawienie(k, v)) for k, v in _USTAWIENIA_PRZYPOMNIEN.items()}


@app.put("/api/admin/ustawienia")
def admin_put_ustawienia(body: dict, admin: dict = Depends(require_admin)):
    for k, v in body.items():
        if k not in _USTAWIENIA_PRZYPOMNIEN:
            raise HTTPException(400, f"Nieznane ustawienie: {k}")
        try:
            iv = int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{k}: wartość musi być liczbą dni")
        if not 0 <= iv <= 60:
            raise HTTPException(400, f"{k}: zakres 0-60 dni")
        database.set_ustawienie(k, str(iv))
    return {"ok": True}


@app.get("/api/admin/osoby")
def admin_osoby(admin: dict = Depends(require_admin)):
    with database.get_db() as cur:
        cur.execute("""SELECT osoba, COUNT(*) AS ile FROM wydatki
                       WHERE osoba IS NOT NULL AND osoba <> ''
                       GROUP BY osoba ORDER BY osoba""")
        return [dict(r) for r in cur.fetchall()]


@app.post("/api/admin/rename-osoba")
def rename_osoba(body: dict, admin: dict = Depends(require_admin)):
    stara = (body.get("stara") or "").strip()
    nowa = (body.get("nowa") or "").strip()
    if not stara or not nowa:
        raise HTTPException(status_code=400, detail="Podaj stara i nowa")
    with database.get_db() as cur:
        cur.execute("UPDATE wydatki SET osoba=%s WHERE osoba=%s", (nowa, stara))
        count = cur.rowcount
    return {"zaktualizowane": count}


@app.post("/api/admin/import-data")
def import_data(body: dict, admin: dict = Depends(require_admin)):
    from collections import defaultdict
    wydatki = body.get("wydatki", [])
    pozycje_all = body.get("pozycje", [])
    household_id = body.get("household_id", 1)
    poz_by_wydatek = defaultdict(list)
    for p in pozycje_all:
        poz_by_wydatek[p["wydatek_id"]].append(p)
    count_w = 0
    count_p = 0
    for w in wydatki:
        pozycje = poz_by_wydatek.get(w["id"], [])
        database.create_wydatek(
            data=w["data"], sklep=w.get("sklep"), suma=w["suma"],
            osoba=w.get("osoba", "Adam"), notatki=w.get("notatki"),
            zdjecie=None, pozycje=pozycje,
            waluta=w.get("waluta", "PLN"), kurs=w.get("kurs", 1.0),
            household_id=household_id,
        )
        count_w += 1
        count_p += len(pozycje)
    return {"imported_wydatki": count_w, "imported_pozycje": count_p}


@app.post("/api/admin/invite")
def admin_create_invite(request: Request, body: dict, admin: dict = Depends(require_admin)):
    hid = body.get("household_id")
    if not hid:
        raise HTTPException(status_code=400, detail="Podaj household_id")
    code = database.create_invitation(int(hid), admin["user_id"])
    base_url = str(request.base_url).rstrip("/")
    return {"link": f"{base_url}/join/{code}", "code": code}


@app.get("/api/admin/users")
def admin_users(admin: dict = Depends(require_admin)):
    return database.get_all_users()


@app.patch("/api/admin/users/{user_id}")
async def admin_user_update(user_id: int, body: dict, admin: dict = Depends(require_admin)):
    if user_id == admin["user_id"]:
        raise HTTPException(400, "Nie możesz zawiesić ani zablokować własnego konta administratora.")
    if "status" in body:
        ok = await run_in_threadpool(database.set_user_status, user_id, body.get("status"))
        if not ok:
            raise HTTPException(400, "Nieprawidłowy status")
    if "ai_zablokowane" in body:
        await run_in_threadpool(database.set_user_ai, user_id, bool(body.get("ai_zablokowane")))
    return {"ok": True}


# --- Działy sklepowe (wzorcowa baza, zarządzana przez admina) ---

@app.get("/api/admin/dzialy")
def admin_dzialy(admin: dict = Depends(require_admin)):
    return database.get_dzialy()


@app.post("/api/admin/dzialy", status_code=201)
def admin_dzial_add(body: dict, admin: dict = Depends(require_admin)):
    nazwa = (body.get("nazwa") or "").strip()
    if not nazwa:
        raise HTTPException(400, "Podaj nazwę działu")
    return database.add_dzial((body.get("strefa") or "").strip(), nazwa[:80], (body.get("slowa") or "").strip())


@app.put("/api/admin/dzialy/{dzial_id}")
def admin_dzial_update(dzial_id: int, body: dict, admin: dict = Depends(require_admin)):
    nazwa = (body.get("nazwa") or "").strip()
    if not nazwa:
        raise HTTPException(400, "Podaj nazwę działu")
    ok = database.update_dzial(dzial_id, (body.get("strefa") or "").strip(), nazwa[:80], (body.get("slowa") or "").strip())
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    return {"ok": True}


@app.delete("/api/admin/dzialy/{dzial_id}")
def admin_dzial_delete(dzial_id: int, admin: dict = Depends(require_admin)):
    if not database.delete_dzial(dzial_id):
        raise HTTPException(404, "Nie znaleziono")
    return {"ok": True}


@app.post("/api/admin/dzialy/kolejnosc")
def admin_dzialy_reorder(body: dict, admin: dict = Depends(require_admin)):
    try:
        ids = [int(x) for x in (body.get("ids") or [])]
    except (TypeError, ValueError):
        raise HTTPException(400, "Nieprawidłowa lista id")
    database.reorder_dzialy(ids)
    return {"ok": True}


# --- AI processing ---

import anthropic as _anthropic


def _ai_http_error(e: Exception) -> HTTPException:
    """Tłumaczy wyjątki z warstwy AI na czytelne dla użytkownika komunikaty HTTP."""
    if isinstance(e, ai_processor.ObrazError):
        return HTTPException(status_code=400, detail=str(e))
    if isinstance(e, ai_processor.RozpoznanieError):
        return HTTPException(status_code=422, detail=str(e))
    if isinstance(e, _anthropic.AuthenticationError):
        return HTTPException(status_code=502, detail=(
            "Błąd konfiguracji serwera — nieprawidłowy klucz Claude API. "
            "Skontaktuj się z administratorem."))
    if isinstance(e, _anthropic.RateLimitError):
        return HTTPException(status_code=503, detail=(
            "Zbyt wiele zapytań do Claude AI w krótkim czasie. "
            "Odczekaj około minuty i spróbuj ponownie."))
    if isinstance(e, _anthropic.BadRequestError):
        return HTTPException(status_code=400, detail=(
            "Claude AI odrzucił żądanie — najczęściej oznacza to uszkodzony lub "
            "nieobsługiwany plik. Zdjęcie zapisz jako JPG, a PDF o wielu stronach "
            "podziel albo prześlij jako zdjęcie i spróbuj ponownie."))
    if isinstance(e, _anthropic.APIConnectionError):
        return HTTPException(status_code=503, detail=(
            "Brak połączenia z serwerami Claude AI. "
            "Sprawdź połączenie z internetem i spróbuj ponownie."))
    if isinstance(e, _anthropic.APIStatusError):
        return HTTPException(status_code=503, detail=(
            f"Serwery Claude AI są chwilowo niedostępne (kod {e.status_code}). "
            "Spróbuj ponownie za kilka minut."))
    return HTTPException(status_code=502, detail=f"Nieoczekiwany błąd analizy: {e}")


def _blokada_ai(user: dict):
    if user.get("ai_zablokowane"):
        raise HTTPException(status_code=403, detail=(
            "Funkcje AI zostały wyłączone dla Twojego konta przez administratora. "
            "Możesz dodawać wydatki ręcznie (zakładka „Ręcznie” przy dodawaniu)."))


def _konta_dla_wskazowki(hid: int | None, kontekst: str) -> list[dict]:
    """Konta gospodarstwa — tylko gdy jest wskazówka, bo tylko wtedy AI ich użyje.

    Bez wskazówki nie ma po co dokładać nazw kont do promptu ani pytać o nie bazy.
    """
    if not (hid and kontekst.strip()):
        return []
    return database.get_konta(hid)


def _ze_wskazowki(results: list[dict], konta: list[dict], hier: dict) -> None:
    """Przekłada pola podpowiedziane przez AI na dane, które przyjmie baza.

    Model dostaje NAZWY kont, a do zapisu idzie `konto_id` — i tylko wtedy, gdy
    nazwa pasuje do istniejącego konta. Nietrafiona nazwa jest po cichu pomijana:
    lepiej konto domyślne niż obce. Kategorię kontekstową sprawdzamy w hierarchii
    gospodarstwa, żeby do bazy nie wszedł wymyślony dział.
    """
    po_nazwie = {(k["nazwa"] or "").strip().lower(): k["id"] for k in konta}
    for r in results:
        konto = r.pop("konto", None)
        if isinstance(konto, str) and konto.strip().lower() in po_nazwie:
            r["konto_id"] = po_nazwie[konto.strip().lower()]

        okazja = r.get("okazja")
        r["okazja"] = okazja.strip()[:100] if isinstance(okazja, str) and okazja.strip() else None

        glowna = r.get("kontekst_kategoria")
        pod = r.get("kontekst_podkategoria")
        if isinstance(glowna, str) and glowna in hier:
            r["kontekst_kategoria"] = glowna
            r["kontekst_podkategoria"] = pod if isinstance(pod, str) and pod in (hier.get(glowna) or []) else None
        else:
            r["kontekst_kategoria"] = None
            r["kontekst_podkategoria"] = None


@app.post("/api/process-image")
async def process_image(
    file: UploadFile = File(...),
    osoba: str = Form("Adam"),
    kontekst: str = Form(""),
    current_user: dict = Depends(get_current_user),
):
    _blokada_ai(current_user)
    hid = current_user["household_id"]
    hier = database.get_household_hierarchia(hid) if hid else None
    content = await file.read()
    # Zdjęcie czy PDF rozstrzyga ai_processor po nagłówku pliku — typ z telefonu
    # bywa pusty, więc domyślna wartość jest tylko podpowiedzią.
    mime = file.content_type or "image/jpeg"
    konta = _konta_dla_wskazowki(hid, kontekst)
    try:
        results, usage = await asyncio.to_thread(
            ai_processor.process_image, content, mime, kontekst or None, hier,
            [k["nazwa"] for k in konta])
    except Exception as e:
        raise _ai_http_error(e)
    database.log_api_usage(hid, "process-image", usage["input_tokens"], usage["output_tokens"],
                           current_user["user_id"])
    _ze_wskazowki(results, konta, hier or ai_processor.KATEGORIE_HIERARCHIA)
    for r in results:
        r["osoba"] = osoba
    return results


@app.post("/api/process-text")
async def process_text(payload: dict, current_user: dict = Depends(get_current_user)):
    _blokada_ai(current_user)
    text = payload.get("text", "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Brak tekstu")
    kontekst = payload.get("kontekst", "").strip() or None
    hid = current_user["household_id"]
    hier = database.get_household_hierarchia(hid) if hid else None
    konta = _konta_dla_wskazowki(hid, kontekst or "")
    try:
        results, usage = await asyncio.to_thread(ai_processor.process_text, text, kontekst, hier,
                                                 [k["nazwa"] for k in konta])
    except Exception as e:
        raise _ai_http_error(e)
    database.log_api_usage(current_user["household_id"], "process-text",
                           usage["input_tokens"], usage["output_tokens"], current_user["user_id"])
    _ze_wskazowki(results, konta, hier or ai_processor.KATEGORIE_HIERARCHIA)
    osoba = payload.get("osoba", "Adam")
    for r in results:
        r["osoba"] = osoba
    return results


# --- CRUD wydatki ---

class PozycjaIn(BaseModel):
    nazwa: str
    cena: float
    ilosc: float = 1
    kategoria_glowna: str = "Inne"
    kategoria: str


class WydatekIn(BaseModel):
    data: str
    sklep: str | None = None
    suma: float
    osoba: str = "Adam"
    notatki: str | None = None
    waluta: str = "PLN"
    kurs: float = 1.0
    pozycje: list[PozycjaIn]
    okazja: str | None = None
    kontekst_kategoria: str | None = None
    kontekst_podkategoria: str | None = None
    konto_id: int | None = None


@app.post("/api/wydatki", status_code=201)
def create_wydatek(body: WydatekIn, current_user: dict = Depends(get_current_user)):
    wid = database.create_wydatek(
        data=body.data,
        sklep=body.sklep,
        suma=body.suma,
        osoba=body.osoba,
        notatki=body.notatki,
        zdjecie=None,
        pozycje=[p.model_dump() for p in body.pozycje],
        waluta=body.waluta,
        kurs=body.kurs,
        household_id=current_user["household_id"],
        okazja=body.okazja,
        kontekst_kategoria=body.kontekst_kategoria,
        kontekst_podkategoria=body.kontekst_podkategoria,
        konto_id=body.konto_id,
    )
    return {"id": wid}


@app.post("/api/wydatki-z-plikiem", status_code=201)
async def create_wydatek_z_plikiem(
    data: str = Form(...),
    sklep: str = Form(""),
    suma: float = Form(...),
    osoba: str = Form("Adam"),
    notatki: str = Form(""),
    waluta: str = Form("PLN"),
    kurs: float = Form(1.0),
    pozycje_json: str = Form(...),
    file: UploadFile | None = File(None),
    current_user: dict = Depends(get_current_user),
):
    import json as _json

    pozycje = _json.loads(pozycje_json)
    zdjecie = None
    if file and file.filename:
        dest = UPLOADS_DIR / file.filename
        dest.write_bytes(await file.read())
        zdjecie = file.filename

    wid = database.create_wydatek(
        data=data,
        sklep=sklep or None,
        suma=suma,
        osoba=osoba,
        notatki=notatki or None,
        zdjecie=zdjecie,
        pozycje=pozycje,
        waluta=waluta,
        kurs=kurs,
        household_id=current_user["household_id"],
    )
    return {"id": wid}


@app.get("/api/wydatki")
def list_wydatki(month: str | None = None, osoba: str | None = None,
                 kategoria: str | None = None, od: str | None = None, do: str | None = None,
                 okazja: str | None = None, kontekst: bool = False,
                 wyklucz: list[str] = Query(default=[]),
                 current_user: dict = Depends(get_current_user)):
    if current_user["household_id"]:
        database.naliczaj_cykliczne(current_user["household_id"])
    return database.get_wydatki(month=month, osoba=osoba, kategoria=kategoria,
                                od=od, do=do, okazja=okazja, kontekst=kontekst,
                                wyklucz=wyklucz or None,
                                household_id=current_user["household_id"])


@app.get("/api/szukaj")
def szukaj(q: str = "", current_user: dict = Depends(get_current_user)):
    q = (q or "").strip()
    if len(q) < 2 or not current_user["household_id"]:
        return {"wydatki": [], "suma_pozycji": 0, "liczba_pozycji": 0, "q": q}
    wynik = database.szukaj_wydatki(q, current_user["household_id"])
    wynik["q"] = q
    return wynik


@app.get("/api/ceny")
def ceny(q: str = "", kategoria_glowna: str | None = None, kategoria: str | None = None,
         current_user: dict = Depends(get_current_user)):
    q = (q or "").strip()
    if len(q) < 2 or not current_user["household_id"]:
        return {"punkty": [], "sklepy": [], "podsumowanie": {}, "liczba": 0,
                "odrzucone": 0, "kategorie": [], "q": q}
    wynik = database.historia_cen(q, current_user["household_id"],
                                  kategoria_glowna=kategoria_glowna, kategoria=kategoria)
    wynik["q"] = q
    return wynik


@app.get("/api/wydatki/{wydatek_id}")
def get_wydatek(wydatek_id: int, current_user: dict = Depends(get_current_user)):
    row = database.get_wydatek(wydatek_id)
    if not row:
        raise HTTPException(status_code=404, detail="Nie znaleziono")
    if row.get("household_id") != current_user["household_id"]:
        raise HTTPException(status_code=403, detail="Brak dostępu")
    return row


@app.put("/api/wydatki/{wydatek_id}")
def update_wydatek(wydatek_id: int, body: WydatekIn, current_user: dict = Depends(get_current_user)):
    ok = database.update_wydatek(
        wydatek_id=wydatek_id,
        data=body.data,
        sklep=body.sklep,
        suma=body.suma,
        osoba=body.osoba,
        notatki=body.notatki,
        pozycje=[p.model_dump() for p in body.pozycje],
        okazja=body.okazja,
        kontekst_kategoria=body.kontekst_kategoria,
        kontekst_podkategoria=body.kontekst_podkategoria,
        konto_id=body.konto_id,
        household_id=current_user["household_id"],
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Nie znaleziono")
    return {"ok": True}


@app.get("/api/admin/rekat-preview")
def rekat_preview(month: str | None = None, od: str | None = None, do: str | None = None,
                  admin: dict = Depends(require_admin)):
    pozycje = database.get_pozycje_do_rekat(month=month, od=od, do=do,
                                            household_id=admin["household_id"])
    return {"liczba": len(pozycje), "szacowane_paczki": -(-len(pozycje) // 25)}


@app.post("/api/admin/rekategoryzuj")
async def rekategoryzuj(body: dict, admin: dict = Depends(require_admin)):
    """Ponowna kategoryzacja pozycji przez AI. Ograniczona do gospodarstwa admina
    — wcześniej zapytanie nie filtrowało po household_id i przepisywało kategorie
    w całej bazie. Hierarchia brana z gospodarstwa, żeby przeliczenie nie cofało
    własnych kategorii do zestawu domyślnego."""
    hid = admin["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    month = body.get("month")
    od = body.get("od")
    do = body.get("do")
    pozycje = database.get_pozycje_do_rekat(month=month, od=od, do=do, household_id=hid)
    if not pozycje:
        return {"zaktualizowane": 0}

    hierarchia = database.get_household_hierarchia(hid)

    BATCH = 25
    wszystkie = []
    total_in, total_out = 0, 0
    for i in range(0, len(pozycje), BATCH):
        paczka = pozycje[i:i + BATCH]
        wynik, usage = await asyncio.to_thread(ai_processor.rekategoryzuj_batch, paczka, hierarchia)
        wszystkie.extend(wynik)
        total_in += usage["input_tokens"]
        total_out += usage["output_tokens"]
    database.log_api_usage(hid, "rekategoryzuj", total_in, total_out, current_user["user_id"])
    zaktualizowane = database.update_pozycje_kategorie(wszystkie, household_id=hid)
    return {"zaktualizowane": zaktualizowane, "przetworzone": len(wszystkie)}


@app.patch("/api/wydatki/{wydatek_id}/notatki")
def patch_notatki(wydatek_id: int, body: dict, current_user: dict = Depends(get_current_user)):
    ok = database.update_notatki(wydatek_id, body.get("notatki", ""), household_id=current_user["household_id"])
    if not ok:
        raise HTTPException(status_code=404, detail="Nie znaleziono")
    return {"ok": True}


@app.delete("/api/wydatki/{wydatek_id}")
def delete_wydatek(wydatek_id: int, current_user: dict = Depends(get_current_user)):
    ok = database.delete_wydatek(wydatek_id, household_id=current_user["household_id"])
    if not ok:
        raise HTTPException(status_code=404, detail="Nie znaleziono")
    return {"ok": True}


# --- statystyki ---

@app.get("/api/analiza/state")
def get_analiza_state(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        return {"groups": [], "pool": []}
    return database.get_analiza_state(hid)


@app.post("/api/analiza/state")
def save_analiza_state(body: dict, current_user: dict = Depends(get_current_user)):
    import json as _json
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    database.save_analiza_state(hid, _json.dumps(body.get("groups", [])), _json.dumps(body.get("pool", [])))
    return {"ok": True}


# --- Doradca budżetowy (analiza AI) ---

class RaportIn(BaseModel):
    miesiace: int = 3
    kontekst: str | None = None


def _raport_response(row: dict) -> dict:
    import json as _json
    return {
        "id": row.get("id"),
        "raport": _json.loads(row["raport_json"]),
        "miesiace": row["miesiace"],
        "kontekst": row["kontekst"],
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
    }


class ProfilIn(BaseModel):
    tresc: str


@app.get("/api/analiza/profil")
def get_analiza_profil(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    return database.get_profil_ai(hid)


@app.post("/api/analiza/profil", status_code=201)
def add_analiza_profil(body: ProfilIn, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    tresc = body.tresc.strip()
    if not tresc:
        raise HTTPException(400, "Pusta treść")
    if len(tresc) > 500:
        raise HTTPException(400, "Maksymalnie 500 znaków")
    wid = database.add_profil_ai(hid, tresc)
    return {"id": wid, "tresc": tresc}


@app.delete("/api/analiza/profil/{wpis_id}")
def delete_analiza_profil(wpis_id: int, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    if not database.delete_profil_ai(wpis_id, hid):
        raise HTTPException(404, "Nie znaleziono wpisu")
    return {"ok": True}


@app.get("/api/analiza/raporty")
def list_analiza_raporty(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    return database.list_raporty_ai(hid)


@app.get("/api/analiza/raport")
def get_analiza_raport(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    row = database.get_raport_ai(hid)
    return _raport_response(row) if row else {"raport": None}


@app.get("/api/analiza/raport/{raport_id}")
def get_analiza_raport_by_id(raport_id: int, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    row = database.get_raport_ai(hid, raport_id)
    if not row:
        raise HTTPException(404, "Nie znaleziono raportu")
    return _raport_response(row)


@app.delete("/api/analiza/raport/{raport_id}")
def delete_analiza_raport(raport_id: int, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    if not database.delete_raport_ai(raport_id, hid):
        raise HTTPException(404, "Nie znaleziono raportu")
    return {"ok": True}


@app.post("/api/analiza/raport")
def generuj_analiza_raport(body: RaportIn, current_user: dict = Depends(get_current_user)):
    import json as _json
    _blokada_ai(current_user)
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    miesiace = max(1, min(body.miesiace, 24))
    try:
        dane = database.zbierz_dane_budzet(hid, miesiace)
    except Exception as e:
        raise HTTPException(500, f"Błąd przygotowania danych do analizy: {e}")
    if not dane["wydatki_per_miesiac"]:
        raise HTTPException(400, "Za mało danych do analizy — dodaj najpierw kilka wydatków.")
    profil = [p["tresc"] for p in database.get_profil_ai(hid)]
    try:
        raport, usage = ai_processor.analizuj_budzet(dane, body.kontekst, profil)
    except Exception as e:
        raise HTTPException(502, f"Nie udało się wygenerować analizy: {e}")
    # liczby kondycji zawsze z systemu — model bywa kreatywny w arytmetyce
    kw = dane["kondycja_wyliczona"]
    kondycja = raport.setdefault("kondycja", {})
    kondycja["wydatki_mies"] = kw["wydatki_mies"]
    kondycja["wplywy_mies"] = kw["wplywy_mies"]
    kondycja["bilans_mies"] = kw["bilans_mies"]
    database.log_api_usage(hid, "analiza-raport", usage["input_tokens"], usage["output_tokens"],
                           current_user["user_id"])
    try:
        rid = database.save_raport_ai(hid, miesiace, body.kontekst,
                                      _json.dumps(raport, ensure_ascii=False), "claude-sonnet-4-6")
        row = database.get_raport_ai(hid, rid)
        return _raport_response(row)
    except Exception as e:
        # raport już wygenerowany (i opłacony) — pokaż go mimo problemu z zapisem historii
        from datetime import datetime as _dt
        return {"id": None, "raport": raport, "miesiace": miesiace, "kontekst": body.kontekst,
                "created_at": _dt.utcnow().isoformat(),
                "blad_zapisu": f"Raport nie zapisał się w historii: {e}"}


@app.get("/api/kategorie")
def get_kategorie(current_user: dict = Depends(get_current_user)):
    """Hierarchia dla INTERFEJSU — z doklejoną kategorią systemową.

    „Korekta salda" powstaje wyłącznie z inwentaryzacji konta i celowo NIE
    siedzi w `KATEGORIE_HIERARCHIA`: stamtąd bierze się lista podawana modelowi
    przy odczycie paragonu, a model nie ma prawa przypisać zakupu do korekty
    salda. Interfejs musi ją jednak znać, bo listy wyboru kategorii budują się
    z tej odpowiedzi — bez niej otwarcie takiego wydatku do edycji podmieniłoby
    kategorię na pierwszą z listy i po cichu zepsuło zapis.
    """
    hid = current_user["household_id"]
    custom = database.get_household_hierarchia(hid) if hid else None
    hier = dict(custom if custom is not None else ai_processor.KATEGORIE_HIERARCHIA)
    hier.setdefault(database.KATEGORIA_KOREKTY, [database.KATEGORIA_KOREKTY])
    return hier


@app.put("/api/kategorie")
def save_kategorie(body: dict, current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    hier = body.get("hierarchia")
    if not isinstance(hier, dict) or not hier:
        raise HTTPException(400, "Nieprawidłowa hierarchia")
    database.save_household_hierarchia(hid, hier)
    return {"ok": True}


@app.get("/api/kategorie/template")
def get_kategorie_template():
    return ai_processor.KATEGORIE_HIERARCHIA


@app.post("/api/import")
async def import_data_user(body: dict, current_user: dict = Depends(get_current_user)):
    """Wczytanie pliku z „↓ Backup" do własnego, PUSTEGO gospodarstwa — ścieżka
    powrotu po wypisaniu się i założeniu nowego. Warunek pustego gospodarstwa
    sprawdza database.import_household_data (w tej samej transakcji)."""
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(status_code=400, detail="Brak gospodarstwa")
    if current_user.get("role") != "owner":
        raise HTTPException(status_code=403, detail="Dane może wczytać tylko właściciel gospodarstwa.")
    try:
        liczniki = await run_in_threadpool(database.import_household_data, hid, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **liczniki}


@app.get("/api/export")
def export_data(current_user: dict = Depends(get_current_user)):
    from fastapi.responses import JSONResponse
    import json
    hid = current_user["household_id"]
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    # kopię pobiera każdy członek, nie tylko właściciel — inaczej osoba wypisująca
    # się z gospodarstwa nie mogłaby zabrać ze sobą własnych danych
    data = database.export_household_data(hid)
    data["exported_at"] = __import__("datetime").datetime.utcnow().isoformat() + "Z"
    data["household_id"] = hid
    content = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    from fastapi.responses import Response
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename=budzet_backup_{__import__('datetime').date.today()}.json"},
    )


@app.get("/api/stats/kategorie")
def stats_kategorie(month: str | None = None, osoba: str | None = None,
                    od: str | None = None, do: str | None = None,
                    kontekst: bool = False,
                    current_user: dict = Depends(get_current_user)):
    return database.stats_kategorie(month=month, osoba=osoba,
                                    od=od, do=do, kontekst=kontekst,
                                    household_id=current_user["household_id"])


@app.get("/api/stats/pozycje-subkat")
def stats_pozycje_subkat(kategoria: str, month: str | None = None, osoba: str | None = None,
                         kategoria_glowna: str | None = None, od: str | None = None,
                         do: str | None = None, kontekst: bool = False,
                         current_user: dict = Depends(get_current_user)):
    return database.stats_pozycje_subkat(kategoria=kategoria, month=month, osoba=osoba,
                                         kategoria_glowna=kategoria_glowna, od=od, do=do,
                                         kontekst=kontekst,
                                         household_id=current_user["household_id"])


@app.get("/api/stats/subkategorie")
def stats_subkategorie(kategoria_glowna: str, month: str | None = None, osoba: str | None = None,
                       od: str | None = None, do: str | None = None, kontekst: bool = False,
                       current_user: dict = Depends(get_current_user)):
    return database.stats_subkategorie(kategoria_glowna=kategoria_glowna, month=month, osoba=osoba,
                                       od=od, do=do, kontekst=kontekst,
                                       household_id=current_user["household_id"])


@app.get("/api/stats/subkategorie-all")
def stats_subkategorie_all(month: str | None = None, osoba: str | None = None,
                           od: str | None = None, do: str | None = None,
                           kontekst: bool = False,
                           current_user: dict = Depends(get_current_user)):
    return database.stats_subkategorie_all(month=month, osoba=osoba, od=od, do=do,
                                           kontekst=kontekst,
                                           household_id=current_user["household_id"])


@app.get("/api/stats/miesiace")
def stats_miesiace(n: int = 6, osoba: str | None = None, kategoria: str | None = None,
                   wyklucz: list[str] = Query(default=[]),
                   current_user: dict = Depends(get_current_user)):
    return database.stats_miesiace(n=n, osoba=osoba, kategoria=kategoria,
                                   wyklucz=wyklucz or None,
                                   household_id=current_user["household_id"])


@app.get("/api/stats/sklepy")
def stats_sklepy(month: str | None = None, osoba: str | None = None,
                 limit: int = 10, kategoria: str | None = None,
                 od: str | None = None, do: str | None = None,
                 wyklucz: list[str] = Query(default=[]),
                 current_user: dict = Depends(get_current_user)):
    return database.stats_sklepy(month=month, osoba=osoba, limit=limit, kategoria=kategoria,
                                 od=od, do=do, wyklucz=wyklucz or None,
                                 household_id=current_user["household_id"])


@app.get("/api/stats/dziennie")
def stats_dziennie(month: str | None = None, osoba: str | None = None,
                   kategoria: str | None = None, od: str | None = None, do: str | None = None,
                   wyklucz: list[str] = Query(default=[]),
                   current_user: dict = Depends(get_current_user)):
    return database.stats_dziennie(month=month, osoba=osoba, kategoria=kategoria,
                                   od=od, do=do, wyklucz=wyklucz or None,
                                   household_id=current_user["household_id"])


@app.get("/api/stats/top-produkt")
def stats_top_produkt(kategoria: str, month: str | None = None, osoba: str | None = None,
                      od: str | None = None, do: str | None = None,
                      current_user: dict = Depends(get_current_user)):
    result = database.stats_top_produkt(kategoria=kategoria, month=month, osoba=osoba,
                                        od=od, do=do, household_id=current_user["household_id"])
    return result or {}


@app.get("/api/stats/bilans")
def stats_bilans(month: str | None = None, od: str | None = None, do: str | None = None,
                 current_user: dict = Depends(get_current_user)):
    return database.stats_bilans(current_user["household_id"], month=month, od=od, do=do)


@app.get("/api/analiza/wykluczenia")
def get_analiza_wykluczenia(current_user: dict = Depends(get_current_user)):
    """Kategorie główne pomijane w analizie na dashboardzie (ustawienie gospodarstwa)."""
    return {"kategorie": database.get_analiza_wyklucz(current_user["household_id"])}


@app.put("/api/analiza/wykluczenia")
def put_analiza_wykluczenia(body: dict, current_user: dict = Depends(get_current_user)):
    kat = body.get("kategorie", [])
    if not isinstance(kat, list) or not all(isinstance(x, str) for x in kat):
        raise HTTPException(400, "kategorie musi być listą nazw kategorii")
    database.set_analiza_wyklucz(current_user["household_id"], kat)
    return {"ok": True}


# --- Konta ---

class KontoIn(BaseModel):
    nazwa: str
    typ: str = "bank"
    osoba: str | None = None
    waluta: str = "PLN"
    saldo_poczatkowe: float = 0.0


@app.get("/api/konta")
def api_get_konta(current_user: dict = Depends(get_current_user)):
    if current_user["household_id"]:
        database.naliczaj_cykliczne(current_user["household_id"])
    return database.get_konta(current_user["household_id"])


@app.post("/api/konta", status_code=201)
def api_create_konto(body: KontoIn, current_user: dict = Depends(get_current_user)):
    return database.create_konto(current_user["household_id"], body.nazwa, body.typ,
                                 body.osoba, body.waluta, body.saldo_poczatkowe)


@app.put("/api/konta/{konto_id}")
def api_update_konto(konto_id: int, body: KontoIn, current_user: dict = Depends(get_current_user)):
    ok = database.update_konto(konto_id, current_user["household_id"], body.nazwa, body.typ,
                               body.osoba, body.waluta, body.saldo_poczatkowe)
    if not ok:
        raise HTTPException(404, "Konto nie znalezione")
    return {"ok": True}


@app.delete("/api/konta/{konto_id}")
def api_delete_konto(konto_id: int, current_user: dict = Depends(get_current_user)):
    ok = database.delete_konto(konto_id, current_user["household_id"])
    if not ok:
        raise HTTPException(404, "Konto nie znalezione")
    return {"ok": True}


@app.get("/api/konta/{konto_id}/historia")
def api_historia_konta(konto_id: int, month: str | None = None,
                       current_user: dict = Depends(get_current_user)):
    return database.get_historia_konta(konto_id, current_user["household_id"], month=month)


@app.get("/api/konta/{konto_id}/saldo")
def api_saldo_konta_na_date(konto_id: int, data: str,
                            current_user: dict = Depends(get_current_user)):
    from datetime import date as _date
    try:
        _date.fromisoformat(data)
    except ValueError:
        raise HTTPException(400, "Data w formacie RRRR-MM-DD")
    saldo = database.get_saldo_na_date(konto_id, current_user["household_id"], data)
    if saldo is None:
        raise HTTPException(404, "Konto nie znalezione")
    return {"data": data, "saldo": saldo}


@app.get("/api/konta/{konto_id}/inwentaryzacje")
def api_get_inwentaryzacje(konto_id: int, current_user: dict = Depends(get_current_user)):
    return database.get_inwentaryzacje(konto_id, current_user["household_id"])


@app.delete("/api/konta/{konto_id}/inwentaryzacje/{spis_id}")
def api_delete_inwentaryzacja(konto_id: int, spis_id: int,
                              current_user: dict = Depends(get_current_user)):
    if not database.delete_inwentaryzacja(spis_id, konto_id, current_user["household_id"]):
        raise HTTPException(404, "Spis nie znaleziony")
    return {"ok": True}


class InwentaryzacjaIn(BaseModel):
    data: str
    saldo_rzeczywiste: float
    notatki: str | None = None
    # 'saldo' — cicha korekta punktu startowego konta (domyślnie, jak dotąd);
    # 'transakcja' — różnica staje się wydatkiem albo wpływem „Korekta salda",
    # czyli WCHODZI do statystyk i bilansu okresu.
    tryb: str = "saldo"


@app.post("/api/konta/{konto_id}/inwentaryzacja", status_code=201)
def api_create_inwentaryzacja(konto_id: int, body: InwentaryzacjaIn,
                              current_user: dict = Depends(get_current_user)):
    try:
        return database.create_inwentaryzacja(
            konto_id, current_user["household_id"], body.data,
            body.saldo_rzeczywiste, body.notatki, body.tryb,
            current_user.get("display_name") or current_user.get("name"))
    except ValueError as e:
        raise HTTPException(404, str(e))


# --- Przelewy między kontami ---

class PrzelewIn(BaseModel):
    data: str
    kwota: float
    konto_z_id: int
    konto_na_id: int
    opis: str | None = None
    cel_id: int | None = None   # opcjonalna koperta zasilana tym przelewem


@app.post("/api/przelewy", status_code=201)
def api_create_przelew(body: PrzelewIn, current_user: dict = Depends(get_current_user)):
    if body.kwota <= 0:
        raise HTTPException(400, "Kwota przelewu musi być większa od zera")
    if body.konto_z_id == body.konto_na_id:
        raise HTTPException(400, "Konto źródłowe i docelowe muszą być różne")
    try:
        return database.create_przelew(current_user["household_id"], body.data, body.kwota,
                                       body.konto_z_id, body.konto_na_id, body.opis,
                                       cel_id=body.cel_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/przelewy/{przelew_id}")
def api_get_przelew(przelew_id: int, current_user: dict = Depends(get_current_user)):
    row = database.get_przelew(przelew_id, current_user["household_id"])
    if not row:
        raise HTTPException(404, "Przelew nie znaleziony")
    return row


@app.put("/api/przelewy/{przelew_id}")
def api_update_przelew(przelew_id: int, body: PrzelewIn,
                       current_user: dict = Depends(get_current_user)):
    if body.kwota <= 0:
        raise HTTPException(400, "Kwota przelewu musi być większa od zera")
    if body.konto_z_id == body.konto_na_id:
        raise HTTPException(400, "Konto źródłowe i docelowe muszą być różne")
    try:
        ok = database.update_przelew(przelew_id, current_user["household_id"], body.data,
                                     body.kwota, body.konto_z_id, body.konto_na_id, body.opis)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "Przelew nie znaleziony")
    return {"ok": True}


@app.delete("/api/przelewy/{przelew_id}")
def api_delete_przelew(przelew_id: int, current_user: dict = Depends(get_current_user)):
    ok = database.delete_przelew(przelew_id, current_user["household_id"])
    if not ok:
        raise HTTPException(404, "Przelew nie znaleziony")
    return {"ok": True}


# --- Wydatki cykliczne ---

class CyklicznyIn(BaseModel):
    nazwa: str
    kwota: float
    dzien: int = 1
    kategoria_glowna: str = "Rozrywka i hobby"
    kategoria: str = "Subskrypcje"
    osoba: str
    konto_id: int | None = None
    od_miesiaca: str | None = None
    aktywne: bool = True
    limit_naliczen: int | None = None
    do_miesiaca: str | None = None   # 'YYYY-MM' — miesiąc ostatniego naliczenia
    automatyczny: bool = True
    typ: str = "wydatek"          # 'wydatek' | 'przelew'
    konto_na_id: int | None = None
    cel_id: int | None = None     # przelew cykliczny może zasilać kopertę (cel)


def _waliduj_zakonczenie(body: "CyklicznyIn") -> str | None:
    """Zwraca do_miesiaca jako datę 'YYYY-MM-01' albo None; pilnuje formatu i wykluczania."""
    if body.limit_naliczen is not None and body.limit_naliczen < 1:
        raise HTTPException(400, "Liczba naliczeń musi być większa od zera")
    if not body.do_miesiaca:
        return None
    if body.limit_naliczen is not None:
        raise HTTPException(400, "Wybierz jedno zakończenie: liczbę naliczeń albo miesiąc końcowy")
    import re as _re
    if not _re.fullmatch(r"\d{4}-\d{2}", body.do_miesiaca):
        raise HTTPException(400, "Miesiąc końcowy w formacie RRRR-MM")
    return f"{body.do_miesiaca}-01"


def _waliduj_cykliczny_przelew(body: "CyklicznyIn", household_id: int) -> None:
    if body.typ not in ("wydatek", "przelew"):
        raise HTTPException(400, "Typ musi być 'wydatek' albo 'przelew'")
    if body.typ != "przelew":
        return
    if not body.konto_id or not body.konto_na_id:
        raise HTTPException(400, "Przelew cykliczny wymaga konta źródłowego i docelowego")
    if body.konto_id == body.konto_na_id:
        raise HTTPException(400, "Konto źródłowe i docelowe muszą być różne")
    konta = {k["id"]: k for k in database.get_konta(household_id)}
    if body.konto_id not in konta or body.konto_na_id not in konta:
        raise HTTPException(400, "Konto nie istnieje")
    if konta[body.konto_id]["waluta"] != konta[body.konto_na_id]["waluta"]:
        raise HTTPException(400, "Przelewy możliwe tylko między kontami w tej samej walucie")


@app.get("/api/przypomnienia")
def api_przypomnienia(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        return []
    database.naliczaj_cykliczne(hid)
    return database.get_przypomnienia(hid)


@app.post("/api/platnosci/{platnosc_id}/potwierdz")
def api_potwierdz_platnosc(platnosc_id: int, current_user: dict = Depends(get_current_user)):
    try:
        wid = database.potwierdz_platnosc(platnosc_id, current_user["household_id"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    if wid is None:
        raise HTTPException(404, "Nie znaleziono oczekującej płatności")
    return {"ok": True, "wydatek_id": wid}


@app.get("/api/przypomnienia/archiwum")
def api_archiwum_powiadomien(current_user: dict = Depends(get_current_user)):
    hid = current_user["household_id"]
    if not hid:
        return []
    return database.get_archiwum_powiadomien(hid)


# --- Powiadomienia push ---

@app.get("/api/push/stan")
def api_push_stan(current_user: dict = Depends(get_current_user)):
    """Czym dysponuje przeglądarka: klucz publiczny do zapisu i informacja, czy
    to konto ma już gdziekolwiek włączone powiadomienia. `dostepne=False` znaczy,
    że na serwerze nie ma kluczy VAPID — przełącznik chowamy zamiast pokazywać
    coś, co i tak nie zadziała."""
    wyciszone = database.get_push_wylaczone(current_user["user_id"])
    return {
        "dostepne": push.skonfigurowane(),
        "klucz": push.klucz_publiczny(),
        "brakuje": push.czego_brakuje(),
        "wlaczone": database.ma_push_subskrypcje(current_user["user_id"]),
        # brak wpisu = rodzaj włączony, więc odwracamy tu, a nie w przeglądarce
        "rodzaje": {r: r not in wyciszone for r in push.RODZAJE},
    }


@app.put("/api/push/rodzaje")
def api_push_rodzaje(body: dict, current_user: dict = Depends(get_current_user)):
    """Które rodzaje powiadomień ta osoba chce dostawać. Przyjmujemy tylko znane
    nazwy — nieznany klucz w ciele żądania po cichu ignorujemy, żeby starsza
    przeglądarka z zapamiętanym kodem nie mogła zaśmiecić tabeli."""
    for rodzaj in push.RODZAJE:
        if rodzaj in body:
            database.ustaw_push_rodzaj(current_user["user_id"], rodzaj, bool(body[rodzaj]))
    return {"ok": True}


@app.post("/api/push/subskrypcja", status_code=201)
def api_push_zapisz(body: dict, current_user: dict = Depends(get_current_user)):
    endpoint = (body.get("endpoint") or "").strip()
    klucze = body.get("keys") or {}
    p256dh, auth_k = (klucze.get("p256dh") or "").strip(), (klucze.get("auth") or "").strip()
    if not (endpoint and p256dh and auth_k):
        raise HTTPException(400, "Niekompletna subskrypcja")
    database.zapisz_push_subskrypcje(current_user["user_id"], endpoint, p256dh, auth_k)
    return {"ok": True}


@app.delete("/api/push/subskrypcja")
def api_push_usun(endpoint: str = Query(default=""),
                  current_user: dict = Depends(get_current_user)):
    """Bez `endpoint` wyłącza powiadomienia na wszystkich urządzeniach naraz."""
    if endpoint:
        database.usun_push_subskrypcje(endpoint)
    else:
        database.usun_push_subskrypcje_usera(current_user["user_id"])
    return {"ok": True}


@app.post("/api/push/test")
async def api_push_test(current_user: dict = Depends(get_current_user)):
    """Wysyła próbne powiadomienie do siebie. Bez tego diagnozowanie pusha na
    telefonie jest zgadywanką — nie widać, czy nie doszło z powodu kluczy,
    subskrypcji, czy ustawień systemowych."""
    ile = await run_in_threadpool(
        push.wyslij_do_uzytkownika, current_user["user_id"],
        "Powiadomienia działają", "Tak będą wyglądać przypomnienia o płatnościach.",
        "/powiadomienia", "test",
    )
    if not ile:
        raise HTTPException(400, "Nie udało się wysłać — brak zapisanych urządzeń albo kluczy na serwerze.")
    return {"ok": True, "urzadzen": ile}


@app.post("/api/push/przeglad-test")
async def api_push_przeglad_test(current_user: dict = Depends(get_current_user)):
    """Przegląd tygodnia NA ŻĄDANIE, z własnymi liczbami.

    Powstało z lekcji z przypomnieniami o zadaniach: funkcja chodząca raz na
    tydzień potrafi milczeć miesiącami, a nikt nie zauważy, bo cisza wygląda
    tak samo jak „nic nie masz". Tu sprawdzisz treść i dostarczenie od razu.

    NIE oznaczamy tygodnia jako wysłanego — inaczej próba zabierałaby niedzielny
    przegląd. Z tego samego powodu nie przechodzimy przez `wyslij_przeglad_tygodnia`.
    """
    hid = current_user.get("household_id")
    if not hid:
        raise HTTPException(400, "Brak gospodarstwa")
    import task_db
    p = task_db.przeglad(hid, current_user["user_id"])
    ile = await run_in_threadpool(
        push.wyslij_do_uzytkownika, current_user["user_id"],
        "Przegląd tygodnia (próbny)", push._przeglad_tekst(p), "/task",
        "przeglad-test", "przeglad",
    )
    if not ile:
        raise HTTPException(400, "Nie udało się wysłać — brak urządzeń, kluczy "
                                 "albo ten rodzaj jest wyciszony.")
    return {"ok": True, "urzadzen": ile, "liczby": p}


@app.get("/api/cykliczne")
def api_get_cykliczne(current_user: dict = Depends(get_current_user)):
    return database.get_cykliczne(current_user["household_id"])


@app.post("/api/cykliczne", status_code=201)
def api_create_cykliczny(body: CyklicznyIn, current_user: dict = Depends(get_current_user)):
    if not body.nazwa.strip():
        raise HTTPException(400, "Podaj nazwę")
    if body.kwota <= 0:
        raise HTTPException(400, "Kwota musi być większa od zera")
    if not 1 <= body.dzien <= 31:
        raise HTTPException(400, "Dzień miesiąca musi być z zakresu 1-31")
    do_data = _waliduj_zakonczenie(body)
    _waliduj_cykliczny_przelew(body, current_user["household_id"])
    from datetime import date as _date
    od = body.od_miesiaca or _date.today().strftime("%Y-%m")
    od_data = f"{od}-01" if len(od) == 7 else od
    if do_data and do_data < od_data:
        raise HTTPException(400, "Miesiąc końcowy nie może być wcześniejszy niż początek naliczania")
    wynik = database.create_cykliczny(current_user["household_id"], body.nazwa.strip(),
                                      body.kwota, body.dzien, body.kategoria_glowna,
                                      body.kategoria, body.osoba, body.konto_id, od_data,
                                      body.limit_naliczen, body.automatyczny,
                                      body.typ, body.konto_na_id, do_data,
                                      cel_id=body.cel_id if body.typ == "przelew" else None)
    database.naliczaj_cykliczne(current_user["household_id"])
    return wynik


@app.put("/api/cykliczne/{cykliczny_id}")
def api_update_cykliczny(cykliczny_id: int, body: CyklicznyIn,
                         current_user: dict = Depends(get_current_user)):
    if not 1 <= body.dzien <= 31:
        raise HTTPException(400, "Dzień miesiąca musi być z zakresu 1-31")
    do_data = _waliduj_zakonczenie(body)
    _waliduj_cykliczny_przelew(body, current_user["household_id"])
    ok = database.update_cykliczny(cykliczny_id, current_user["household_id"],
                                   body.nazwa.strip(), body.kwota, body.dzien,
                                   body.kategoria_glowna, body.kategoria, body.osoba,
                                   body.konto_id, body.aktywne, body.limit_naliczen,
                                   body.automatyczny, body.typ, body.konto_na_id, do_data,
                                   cel_id=body.cel_id if body.typ == "przelew" else None)
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    return {"ok": True}


@app.delete("/api/cykliczne/{cykliczny_id}")
def api_delete_cykliczny(cykliczny_id: int, current_user: dict = Depends(get_current_user)):
    ok = database.delete_cykliczny(cykliczny_id, current_user["household_id"])
    if not ok:
        raise HTTPException(404, "Nie znaleziono")
    return {"ok": True}


# ══════════════════ MODUŁ CELE ══════════════════

class CelIn(BaseModel):
    nazwa: str
    kwota_docelowa: float
    konto_id: int | None = None
    termin: str | None = None


class WplataIn(BaseModel):
    data: str
    kwota: float
    opis: str | None = None


class PrzesuniecieCelIn(BaseModel):
    cel_z_id: int
    cel_na_id: int
    kwota: float
    data: str
    opis: str | None = None


class LimitIn(BaseModel):
    kategoria_glowna: str
    kwota_miesieczna: float
    podkategoria: str | None = None


class CelPrzeplywowyIn(BaseModel):
    typ: str          # 'kwota' | 'procent'
    wartosc: float


def _waliduj_konto_celu(household_id: int, konto_id: int | None) -> None:
    """Cel = subkonto: musi być pod kontem typu 'oszczędności'."""
    if not konto_id:
        raise HTTPException(400, "Wybierz konto oszczędnościowe dla celu")
    konto = next((k for k in database.get_konta(household_id) if k["id"] == konto_id), None)
    if not konto:
        raise HTTPException(400, "Konto nie istnieje")
    if konto["typ"] != "oszczędności":
        raise HTTPException(400, "Cele (subkonta) można zakładać tylko na koncie oszczędnościowym")


@app.get("/api/cele")
def api_get_cele(archiwum: bool = False, current_user: dict = Depends(get_current_user)):
    return database.get_cele(current_user["household_id"], aktywne=not archiwum)


@app.post("/api/cele", status_code=201)
def api_create_cel(body: CelIn, current_user: dict = Depends(get_current_user)):
    if not body.nazwa.strip():
        raise HTTPException(400, "Podaj nazwę celu")
    if body.kwota_docelowa <= 0:
        raise HTTPException(400, "Kwota docelowa musi być większa od zera")
    _waliduj_konto_celu(current_user["household_id"], body.konto_id)
    return database.create_cel(current_user["household_id"], body.nazwa.strip(),
                               body.kwota_docelowa, body.konto_id, body.termin)


@app.put("/api/cele/{cel_id}")
def api_update_cel(cel_id: int, body: CelIn, current_user: dict = Depends(get_current_user)):
    if not body.nazwa.strip():
        raise HTTPException(400, "Podaj nazwę celu")
    if body.kwota_docelowa <= 0:
        raise HTTPException(400, "Kwota docelowa musi być większa od zera")
    _waliduj_konto_celu(current_user["household_id"], body.konto_id)
    ok = database.update_cel(cel_id, current_user["household_id"], body.nazwa.strip(),
                             body.kwota_docelowa, body.konto_id, body.termin)
    if not ok:
        raise HTTPException(404, "Cel nie znaleziony")
    return {"ok": True}


@app.delete("/api/cele/{cel_id}")
def api_delete_cel(cel_id: int, current_user: dict = Depends(get_current_user)):
    if not database.delete_cel(cel_id, current_user["household_id"]):
        raise HTTPException(404, "Cel nie znaleziony")
    return {"ok": True}


@app.post("/api/cele/{cel_id}/archiwizuj")
def api_archiwizuj_cel(cel_id: int, current_user: dict = Depends(get_current_user)):
    if not database.set_cel_aktywny(cel_id, current_user["household_id"], False):
        raise HTTPException(404, "Cel nie znaleziony")
    return {"ok": True}


@app.post("/api/cele/{cel_id}/przywroc")
def api_przywroc_cel(cel_id: int, current_user: dict = Depends(get_current_user)):
    if not database.set_cel_aktywny(cel_id, current_user["household_id"], True):
        raise HTTPException(404, "Cel nie znaleziony")
    return {"ok": True}


@app.get("/api/cele/{cel_id}/wplaty")
def api_get_cel_wplaty(cel_id: int, current_user: dict = Depends(get_current_user)):
    return database.get_cel_wplaty(cel_id, current_user["household_id"])


@app.post("/api/cele/{cel_id}/wplaty", status_code=201)
def api_add_cel_wplata(cel_id: int, body: WplataIn, current_user: dict = Depends(get_current_user)):
    if body.kwota == 0:
        raise HTTPException(400, "Kwota nie może być zerowa")
    try:
        return database.add_cel_wplata(cel_id, current_user["household_id"], body.data, body.kwota, body.opis)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/cele/wplaty/{wplata_id}")
def api_delete_cel_wplata(wplata_id: int, current_user: dict = Depends(get_current_user)):
    if not database.delete_cel_wplata(wplata_id, current_user["household_id"]):
        raise HTTPException(404, "Wpłata nie znaleziona")
    return {"ok": True}


@app.post("/api/cele/przesun")
def api_przesun_cele(body: PrzesuniecieCelIn, current_user: dict = Depends(get_current_user)):
    if body.kwota <= 0:
        raise HTTPException(400, "Kwota musi być większa od zera")
    try:
        database.przesun_miedzy_celami(current_user["household_id"], body.cel_z_id,
                                       body.cel_na_id, body.kwota, body.data, body.opis)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/limity")
def api_get_limity(month: str | None = None, current_user: dict = Depends(get_current_user)):
    return database.get_limity(current_user["household_id"], month=month)


@app.post("/api/limity", status_code=201)
def api_upsert_limit(body: LimitIn, current_user: dict = Depends(get_current_user)):
    if not body.kategoria_glowna.strip():
        raise HTTPException(400, "Wybierz kategorię")
    if body.kwota_miesieczna <= 0:
        raise HTTPException(400, "Limit musi być większy od zera")
    pod = (body.podkategoria or "").strip() or None
    return database.upsert_limit(current_user["household_id"], body.kategoria_glowna.strip(),
                                 body.kwota_miesieczna, pod)


@app.delete("/api/limity/{limit_id}")
def api_delete_limit(limit_id: int, current_user: dict = Depends(get_current_user)):
    if not database.delete_limit(limit_id, current_user["household_id"]):
        raise HTTPException(404, "Limit nie znaleziony")
    return {"ok": True}


@app.get("/api/cel-przeplywowy")
def api_get_cel_przeplywowy(month: str | None = None, current_user: dict = Depends(get_current_user)):
    from datetime import date as _date
    cel = database.get_cel_przeplywowy(current_user["household_id"])
    m = month or _date.today().strftime("%Y-%m")
    bil = database.stats_bilans(current_user["household_id"], month=m)
    wynik = {"cel": cel, "miesiac": m, "bilans": bil["bilans"], "wplywy": bil["wplywy"], "wydatki": bil["wydatki"]}
    if cel:
        cel_kwota = cel["wartosc"] if cel["typ"] == "kwota" else round(bil["wplywy"] * cel["wartosc"] / 100, 2)
        wynik["cel_kwota"] = cel_kwota
        wynik["realizacja"] = round(bil["bilans"] / cel_kwota * 100, 1) if cel_kwota > 0 else None
    return wynik


@app.put("/api/cel-przeplywowy")
def api_set_cel_przeplywowy(body: CelPrzeplywowyIn, current_user: dict = Depends(get_current_user)):
    if body.typ not in ("kwota", "procent"):
        raise HTTPException(400, "Typ musi być 'kwota' albo 'procent'")
    if body.wartosc <= 0:
        raise HTTPException(400, "Wartość musi być większa od zera")
    database.set_cel_przeplywowy(current_user["household_id"], body.typ, body.wartosc)
    return {"ok": True}


@app.delete("/api/cel-przeplywowy")
def api_delete_cel_przeplywowy(current_user: dict = Depends(get_current_user)):
    database.delete_cel_przeplywowy(current_user["household_id"])
    return {"ok": True}


# --- Wpływy ---

class WplywIn(BaseModel):
    data: str
    kwota: float
    osoba: str | None = None
    kategoria: str = "Inne"
    opis: str | None = None
    konto_id: int | None = None


@app.get("/api/wplywy")
def api_get_wplywy(month: str | None = None, konto_id: int | None = None,
                   current_user: dict = Depends(get_current_user)):
    return database.get_wplywy(current_user["household_id"], month=month, konto_id=konto_id)


@app.post("/api/wplywy", status_code=201)
def api_create_wplyw(body: WplywIn, current_user: dict = Depends(get_current_user)):
    return database.create_wplyw(current_user["household_id"], body.data, body.kwota,
                                 body.osoba, body.kategoria, body.opis, body.konto_id)


@app.put("/api/wplywy/{wplyw_id}")
def api_update_wplyw(wplyw_id: int, body: WplywIn,
                     current_user: dict = Depends(get_current_user)):
    if body.kwota <= 0:
        raise HTTPException(400, "Kwota musi być większa od zera")
    ok = database.update_wplyw(wplyw_id, current_user["household_id"], body.data, body.kwota,
                               body.osoba, body.kategoria, body.opis, body.konto_id)
    if not ok:
        raise HTTPException(404, "Wpływ nie znaleziony")
    return {"ok": True}


@app.delete("/api/wplywy/{wplyw_id}")
def api_delete_wplyw(wplyw_id: int, current_user: dict = Depends(get_current_user)):
    ok = database.delete_wplyw(wplyw_id, current_user["household_id"])
    if not ok:
        raise HTTPException(404, "Wpływ nie znaleziony")
    return {"ok": True}


@app.post("/api/wplywy/{wplyw_id}/do-salda-poczatkowego")
def api_wplyw_do_salda(wplyw_id: int, current_user: dict = Depends(get_current_user)):
    """Przenosi błędnie wpisany wpływ (faktyczne saldo startowe) do salda
    początkowego konta — saldo bez zmian, kwota znika z przychodów/bilansu."""
    try:
        database.wplyw_do_salda_poczatkowego(wplyw_id, current_user["household_id"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/me/konto-domyslne")
def api_get_konto_domyslne(current_user: dict = Depends(get_current_user)):
    konto_id = database.get_konto_domyslne(current_user["user_id"])
    return {"konto_id": konto_id}


@app.put("/api/me/konto-domyslne")
def api_set_konto_domyslne(body: dict, current_user: dict = Depends(get_current_user)):
    database.set_konto_domyslne(current_user["user_id"], body.get("konto_id"))
    return {"ok": True}
