# -*- coding: utf-8 -*-
"""Programador de campanas: publica posts y reels desde carpetas en Facebook e Instagram.
Corre en tu computadora y habla directamente con la API oficial de Meta."""
import queue
import base64, hashlib, json, mimetypes, os, random, re, shutil, sqlite3, subprocess, sys, tempfile, unicodedata, zipfile, html as _html, threading, time, uuid, webbrowser, io
import urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None

PROGRAMA = 16          # numero de version del programa: sube en cada actualizacion
BASE = Path(os.environ.get("PROGRAMADOR_DIR") or Path(__file__).resolve().parent)
AQUI = Path(__file__).resolve().parent
CARPETA = BASE / "campanas"
DATOS = BASE / "datos"
PUERTO = int(os.environ.get("PROGRAMADOR_PUERTO", "8917"))      # si lo usa otro programa, se busca uno libre
VERSION = os.environ.get("META_VERSION", "v25.0")
GRAPH = os.environ.get("META_GRAPH", "https://graph.facebook.com")
RUPLOAD = os.environ.get("META_RUPLOAD", "https://rupload.facebook.com")
ESPERA = float(os.environ.get("META_ESPERA", "10"))   # segundos entre consultas de estado
CICLO = float(os.environ.get("PROGRAMADOR_CICLO", "20"))
TOLERANCIA_H = 6      # si pasan mas horas (equipo apagado, pausa), NO se publica tarde
MAX_INTENTOS = 3
IMG = {".jpg", ".jpeg", ".png"}
VID = {".mp4", ".mov"}
FMT = "%Y-%m-%dT%H:%M"
REDES = ("fb", "ig", "tt")
NOMBRE_MC = {"fb": "facebook", "ig": "instagram", "tt": "tiktok"}
candado = threading.RLock()

# ---------------------------------------------------------------- semanas epidemiologicas
def inicio_se1(anio):
    """Domingo de la semana que contiene el 4 de enero (la primera con 4+ dias de enero)."""
    d = date(anio, 1, 4)
    return d - timedelta(days=(d.weekday() + 1) % 7)

def semana_epi(d):
    for anio in (d.year + 1, d.year, d.year - 1):
        ini = inicio_se1(anio)
        if d >= ini:
            return anio, (d - ini).days // 7 + 1

# ---------------------------------------------------------------- datos
def bd():
    c = sqlite3.connect(DATOS / "programador.db", timeout=30)
    c.row_factory = sqlite3.Row
    return c

def ejecutar(sql, *args):
    with candado:
        c = bd()
        try:
            with c:
                return c.execute(sql, args).rowcount
        finally:
            c.close()

def filas(sql, *args):
    with candado:
        c = bd()
        try:
            return [dict(r) for r in c.execute(sql, args)]
        finally:
            c.close()

def preparar():
    CARPETA.mkdir(parents=True, exist_ok=True)
    DATOS.mkdir(parents=True, exist_ok=True)
    ejecutar("CREATE TABLE IF NOT EXISTS campanas(nombre TEXT PRIMARY KEY, regla TEXT)")
    ejecutar("""CREATE TABLE IF NOT EXISTS publicaciones(
        id INTEGER PRIMARY KEY, campana TEXT, material TEXT, tipo TEXT, cuando TEXT, texto TEXT,
        redes TEXT, estado TEXT, intentos INTEGER DEFAULT 0, proximo TEXT, detalle TEXT DEFAULT '',
        resultados TEXT DEFAULT '{}', manual INTEGER DEFAULT 0)""")
    ejecutar("CREATE TABLE IF NOT EXISTS recortes(archivo TEXT, red TEXT, caja TEXT, PRIMARY KEY(archivo,red))")
    if "ia" not in {c["name"] for c in filas("PRAGMA table_info(publicaciones)")}:   # datos de una version anterior
        ejecutar("ALTER TABLE publicaciones ADD COLUMN ia INTEGER DEFAULT 0")
    columnas = {c["name"] for c in filas("PRAGMA table_info(publicaciones)")}
    if "enviada" not in columnas:                 # 1 si Metricool ya la recibio alguna vez
        ejecutar("ALTER TABLE publicaciones ADD COLUMN enviada INTEGER DEFAULT 0")
        ejecutar("ALTER TABLE publicaciones ADD COLUMN previo TEXT DEFAULT '[]'")      # lo que Metricool tiene hoy
        ejecutar("ALTER TABLE publicaciones ADD COLUMN mc TEXT DEFAULT '{}'")          # lo que respondio Metricool
        for p in filas("SELECT * FROM publicaciones WHERE estado='exportada'"):
            ejecutar("UPDATE publicaciones SET enviada=1, previo=? WHERE id=?",
                     json.dumps([envio_previo(p["cuando"], p["redes"].split(","))]), p["id"])
    ejecutar("CREATE TABLE IF NOT EXISTS leidos(nombre TEXT PRIMARY KEY)")
    # Si el programa se cerro a media publicacion, no se arriesga un duplicado.
    for p in filas("SELECT * FROM publicaciones WHERE estado='publicando'"):
        res = json.loads(p["resultados"])
        if any(r.get("estado") == "enviando" for r in res.values()):
            ejecutar("UPDATE publicaciones SET estado='revisar', detalle=? WHERE id=?",
                     "El programa se cerró justo al publicar. Mira en la red si salió.", p["id"])
        else:
            ejecutar("UPDATE publicaciones SET estado='aprobada' WHERE id=?", p["id"])

def envio_previo(cuando, redes):
    return {"fecha": cuando[:10], "hora": cuando[11:16], "redes": [NOMBRE_MC[r] for r in redes]}

def quitar_ids(ids):
    """Quita del calendario. Si ya esta en Metricool, queda pendiente avisarle que no la publique."""
    ahora = datetime.now().strftime(FMT)
    return sum(ejecutar("UPDATE publicaciones SET estado=CASE WHEN enviada=1 AND cuando>? THEN 'por_quitar' ELSE 'cancelada' END"
                        " WHERE id=?", ahora, i) for i in ids)

def reenviar(material):
    """Cambio el recorte o la portada: lo que ya se envio y no ha salido se manda otra vez."""
    ejecutar("UPDATE publicaciones SET estado='aprobada' WHERE material=? AND estado='exportada' AND cuando>?",
             material, datetime.now().strftime(FMT))

def config():
    try:
        c = json.loads((DATOS / "config.json").read_text("utf-8"))
    except FileNotFoundError:
        c = {}
    return {"prueba": True, "pausado": False, **c}

def guardar_config(**cambios):
    with candado:
        c = {**config(), **cambios}
        tmp = DATOS / "config.tmp"
        tmp.write_text(json.dumps(c, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, DATOS / "config.json")
        try:
            os.chmod(DATOS / "config.json", 0o600)
        except OSError:
            pass

# ---------------------------------------------------------------- carpetas
def orden_natural(p):
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in re.split(r"(\d+)", p.name) if t]

def leer_texto(p):
    b = p.read_bytes()
    try:
        return b.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return b.decode("cp1252", "replace").strip()

def dentro(rel):
    p = (CARPETA / rel).resolve()
    if CARPETA.resolve() not in p.parents:
        raise ValueError("Ruta no permitida")
    return p

def visibles(d):
    return sorted((x for x in d.iterdir() if not x.name.startswith((".", "~", "_"))), key=orden_natural)

def archivos_de(rel):
    p = dentro(rel)
    if p.is_dir():
        fs = [f for f in visibles(p) if f.suffix.lower() in IMG | VID]
    else:
        fs = [p] if p.is_file() else []
    if not fs:
        raise ValueError("No se encontró el archivo: " + rel)
    return fs

def rel(p):
    try:
        return p.relative_to(CARPETA).as_posix()
    except ValueError:
        return p.relative_to(CARPETA.resolve()).as_posix()

def recortes_de(archivo):
    return {r["red"]: json.loads(r["caja"]) for r in filas("SELECT red,caja FROM recortes WHERE archivo=?", archivo)}

def pixeles(ancho, alto, caja, red):
    """Convierte el recorte (fracciones de la foto) a pixeles, sin salirse de 4:5 a 1.91:1 en Instagram."""
    x, y, w, h = caja
    a, b = min(round(x * ancho), ancho - 1), min(round(y * alto), alto - 1)
    pw, ph = max(1, min(round(w * ancho), ancho - a)), max(1, min(round(h * alto), alto - b))
    if red == "ig" and 0.79 < pw / ph < 0.8:
        ph = int(pw / 0.8)
    if red == "ig" and 1.91 < pw / ph < 1.93:
        pw = int(ph * 1.91)
    return a, b, a + pw, b + ph

def preparar_foto(f, red):
    """Bytes que se envian a cada red: recortados si hay recorte, y siempre JPEG para Instagram."""
    caja = recortes_de(rel(f)).get(red)
    if not caja and (red == "fb" or f.suffix.lower() != ".png"):
        return f.read_bytes(), f.name
    if not Image:
        raise ValueError("Falta Pillow para preparar la foto. Instálalo con: pip install pillow")
    with Image.open(f) as original:
        im = ImageOps.exif_transpose(original)
        perfil = im.info.get("icc_profile") if im.mode == "RGB" else None
        if caja:
            im = im.crop(pixeles(im.width, im.height, caja, red))
        if im.mode != "RGB":
            im = im.convert("RGBA")
            fondo = Image.new("RGB", im.size, "white")
            fondo.paste(im, mask=im.getchannel("A"))
            im = fondo
        s = io.BytesIO()
        im.save(s, "JPEG", quality=95, icc_profile=perfil)
    return s.getvalue(), "foto.jpg"

def material_de(archivo):
    """La publicacion a la que pertenece un archivo: el mismo o su carpeta."""
    p = archivo.split("/")
    return "/".join(p[:2])

def guardar_portada(d):
    a = d["archivo"]
    if dentro(a).suffix.lower() not in VID:
        raise ValueError("La portada solo se elige en los reels")
    if d.get("ms") is None:
        ejecutar("DELETE FROM recortes WHERE archivo=? AND red='portada'", a)
    else:
        ejecutar("INSERT OR REPLACE INTO recortes VALUES(?,'portada',?)", a, json.dumps(max(0, min(600000, int(d["ms"])))))
    reenviar(material_de(a))
    return {}

def guardar_recortes(d):
    for archivo, redes in d["cajas"].items():
        dentro(archivo)
        antes = recortes_de(archivo)
        if any(antes.get(r) != redes.get(r) for r in ("fb", "ig")):
            reenviar(material_de(archivo))
        for red in ("fb", "ig"):
            c = redes.get(red)
            if c is None:
                ejecutar("DELETE FROM recortes WHERE archivo=? AND red=?", archivo, red)
                continue
            x, y, w, h = c = [min(1.0, max(0.0, float(v))) for v in c]
            if w < 0.02 or h < 0.02 or x + w > 1.001 or y + h > 1.001:
                raise ValueError("Recorte no válido")
            ejecutar("INSERT OR REPLACE INTO recortes VALUES(?,?,?)", archivo, red, json.dumps(c))
    return {}

def avisos(fs, tipo, texto):
    a = []
    if not texto:
        a.append("Sin texto")
    if len(texto) > 2200:
        a.append("El texto pasa de 2,200 caracteres (máximo de Instagram)")
    if len(re.findall(r"#\w", texto)) > 30:
        a.append("Más de 30 hashtags (máximo de Instagram)")
    if tipo == "imagen":
        if len(fs) > 10:
            a.append("Más de 10 imágenes en el carrusel")
        for f in fs:
            if f.stat().st_size > 10_000_000:
                a.append(f.name + " pesa más de 10 MB")
            if Image:
                try:
                    with Image.open(f) as im:
                        w, h = im.size
                        if im.getexif().get(274, 1) >= 5:          # foto de celular guardada de lado
                            w, h = h, w
                    x1, y1, x2, y2 = pixeles(w, h, recortes_de(rel(f)).get("ig", [0, 0, 1, 1]), "ig")
                    w, h = x2 - x1, y2 - y1
                    if not 0.8 <= w / h <= 1.91:
                        a.append(f.name + ": recórtala para Instagram (acepta de 4:5 a 1.91:1)")
                    elif w < 500:
                        a.append(f.name + f": en Instagram quedará de solo {w} px de ancho y puede verse borrosa")
                except Exception:
                    a.append(f.name + " no se puede abrir como imagen")
    return a

def materiales(campana):
    d = dentro(campana)
    comun = leer_texto(d / "texto.txt") if (d / "texto.txt").is_file() else ""
    salida = []
    for x in visibles(d):
        problema = None
        if x.is_dir():
            fs = [f for f in visibles(x) if f.suffix.lower() in IMG | VID]
            if not fs:
                continue
            vids = [f for f in fs if f.suffix.lower() in VID]
            tipo = "reel" if vids else "imagen"
            if vids and len(fs) > 1:
                problema = "La carpeta mezcla video con otros archivos: deja un solo video, o solo imágenes"
            txts = sorted((t for t in visibles(x) if t.suffix.lower() == ".txt"), key=lambda t: t.name.lower() != "texto.txt")
            texto = leer_texto(txts[0]) if txts else comun
        elif x.suffix.lower() in IMG | VID:
            fs, tipo = [x], "reel" if x.suffix.lower() in VID else "imagen"
            t = x.with_suffix(".txt")
            texto = leer_texto(t) if t.is_file() else comun
        else:
            continue
        salida.append({"material": rel(x), "nombre": x.name, "tipo": tipo, "texto": texto, "n": len(fs),
                       "archivos": [rel(f) for f in fs], "problema": problema,
                       "avisos": avisos(fs, tipo, texto)})
    return salida

def lista_campanas():
    reglas = {r["nombre"]: json.loads(r["regla"]) for r in filas("SELECT * FROM campanas")}
    salida, ahora = [], datetime.now().strftime(FMT)
    fechas = {}
    for r in filas("SELECT id,material,cuando,estado,redes,texto,detalle,enviada,mc FROM publicaciones WHERE estado NOT IN ('cancelada','por_quitar') ORDER BY cuando,id"):
        r["redes"], r["mc"] = r["redes"].split(","), json.loads(r["mc"])
        fechas.setdefault(r["material"], []).append(r)
    agenda = {r["material"]: r for r in filas(
        "SELECT material, COUNT(*) n, MIN(cuando) proxima FROM publicaciones WHERE estado IN ('borrador','aprobada')"
        " AND cuando>? GROUP BY material", ahora)}
    for d in visibles(CARPETA):
        if d.is_dir():
            ms = materiales(d.name)
            for m in ms:
                a = agenda.get(m["material"])
                m["fechas"] = fechas.get(m["material"], [])
                m["portada"] = recortes_de(m["archivos"][0]).get("portada") if m["tipo"] == "reel" else None
                m["titulo"] = m["nombre"] if dentro(m["material"]).is_dir() else Path(m["nombre"]).stem
                if not m["texto"]:
                    m["propuesta"] = texto_para(m)[0]
                m["programadas"], m["proxima"] = (a["n"], a["proxima"]) if a else (0, None)
            salida.append({"nombre": d.name, "regla": reglas.get(d.name), "materiales": ms,
                           "imagenes": sum(m["tipo"] == "imagen" and not m["problema"] for m in ms),
                           "reels": sum(m["tipo"] == "reel" and not m["problema"] for m in ms),
                           "avisos": [m["nombre"] + ": " + a for m in ms
                                      for a in ([m["problema"]] if m["problema"] else []) + m["avisos"]]})
    return salida

# ---------------------------------------------------------------- plan
def generar(nombre, regla):
    """Reparte los materiales. Solo reemplaza borradores: lo aprobado o publicado no se toca."""
    ini, fin = date.fromisoformat(regla["inicio"]), date.fromisoformat(regla["fin"])
    if fin < ini:
        raise ValueError("La fecha final es anterior a la inicial")
    if (fin - ini).days > 400:
        raise ValueError("El periodo es demasiado largo (máximo 400 días)")
    redes = [r for r in REDES if r in regla.get("redes", [])]
    if not redes:
        raise ValueError("Elige al menos una red")
    for t in ("imagen", "reel"):
        for h in regla[t]["horas"]:
            datetime.strptime(h, "%H:%M")
    todos = [m for m in materiales(nombre) if not m["problema"]]
    ahora, creadas, faltan = datetime.now(), 0, {}
    with candado:
        ejecutar("INSERT OR REPLACE INTO campanas VALUES(?,?)", nombre, json.dumps(regla))
        textos = {m["material"]: texto_para(m) for m in todos}     # antes de borrar los borradores
        ejecutar("DELETE FROM publicaciones WHERE campana=? AND estado='borrador' AND manual=0", nombre)
        previas = filas("SELECT material,tipo,cuando,estado FROM publicaciones WHERE campana=?", nombre)
        ocupados = {(p["tipo"], p["cuando"]) for p in previas}
        for tipo in ("imagen", "reel"):
            r = regla[tipo]
            if not r["dias"] or not r["horas"]:
                continue
            ms = [m for m in todos if m["tipo"] == tipo]
            ultimo, usos, anterior = {}, {}, None
            for p in previas:
                if p["estado"] not in ("cancelada", "simulada", "por_quitar"):
                    ultimo[p["material"]] = max(ultimo.get(p["material"], ""), p["cuando"])
            d = ini
            while d <= fin:
                if (d.weekday() + 1) % 7 in r["dias"]:          # 0 = domingo
                    for h in sorted(set(r["horas"])):
                        cuando = f"{d.isoformat()}T{h}"
                        if datetime.strptime(cuando, FMT) <= ahora or (tipo, cuando) in ocupados:
                            continue
                        libres = ms if regla.get("repetir") else [m for m in ms if m["material"] not in ultimo]
                        if not libres:
                            faltan[tipo] = faltan.get(tipo, 0) + 1
                            continue
                        # el que nunca se ha usado; si no hay, el que lleva mas tiempo sin salir
                        if regla.get("azar"):
                            # al azar por rondas: todos salen una vez antes de repetir, y nunca dos veces seguidas
                            menos = min(usos.get(m["material"], 0) for m in libres)
                            ronda = [m for m in libres if usos.get(m["material"], 0) == menos]
                            m = random.choice([m for m in ronda if m["material"] != anterior] or ronda)
                        else:
                            m = min(libres, key=lambda m: ultimo.get(m["material"], ""))
                        anterior = m["material"]
                        usos[anterior] = usos.get(anterior, 0) + 1
                        ultimo[m["material"]] = cuando
                        ejecutar("INSERT INTO publicaciones(campana,material,tipo,cuando,texto,redes,estado,ia)"
                                 " VALUES(?,?,?,?,?,?,'borrador',?)",
                                 nombre, m["material"], tipo, cuando, textos[m["material"]][0], ",".join(redes),
                                 textos[m["material"]][1])
                        creadas += 1
                d += timedelta(days=1)
    return {"creadas": creadas, "faltan": faltan}

def crear_campana(d):
    nombre = " ".join(d["nombre"].split())
    if not nombre or len(nombre) > 60:
        raise ValueError("Escribe un nombre de hasta 60 caracteres")
    if (re.search(r'[\\/:*?"<>|\x00-\x1f]', nombre) or nombre[0] in "._~" or nombre[-1] == "."
            or re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", nombre, re.I)):
        raise ValueError('El nombre no puede llevar \\ / : * ? " < > | ni empezar o terminar con punto')
    if nombre.lower() in (x.name.lower() for x in CARPETA.iterdir()):
        raise ValueError("Ya existe una campaña con ese nombre")
    (CARPETA / nombre).mkdir()
    guardar_datos_campana({"nombre": nombre, "datos": d.get("datos", ""), "hashtags": d.get("hashtags", "")})
    return {"nombre": nombre}

def mezclar(g):
    """Orden al azar que evita poner el mismo material dos veces seguidas, siempre que se pueda."""
    grupos = {}
    for p in random.sample(g, len(g)):
        grupos.setdefault(p["material"], []).append(p)
    salida, anterior = [], None
    while grupos:
        faltan = sum(map(len, grupos.values()))
        otros = [m for m in grupos if m != anterior] or list(grupos)
        urgente = [m for m in otros if 2 * len(grupos[m]) > faltan]      # si no sale ya, quedaria repetido
        anterior = random.choice(urgente or [m for m in otros for _ in grupos[m]])
        salida.append(grupos[anterior].pop())
        if not grupos[anterior]:
            del grupos[anterior]
    return salida

def accion_grupo(d):
    """Aleatoriza, aprueba o quita varias publicaciones elegidas en el calendario."""
    ids, que, ahora = [int(i) for i in d["ids"]], d["accion"], datetime.now().strftime(FMT)
    with candado:
        ps = [p for i in dict.fromkeys(ids) for p in filas("SELECT * FROM publicaciones WHERE id=?", i)]
        if que == "aleatorizar":
            ps = [p for p in ps if p["estado"] in ("borrador", "aprobada") and p["cuando"] > ahora
                  and p["resultados"] == "{}"]
            n = 0
            for tipo in ("imagen", "reel"):              # cada tipo conserva sus propios dias y horas
                g = sorted((p for p in ps if p["tipo"] == tipo), key=lambda p: (p["cuando"], p["id"]))
                if len(g) < 2:
                    continue
                fechas, mejor = [p["cuando"] for p in g], mezclar(g)
                for p, cuando in zip(mejor, fechas):
                    n += ejecutar("UPDATE publicaciones SET cuando=?, manual=1 WHERE id=? AND estado=?",
                                  cuando, p["id"], p["estado"])
            if not n:
                raise ValueError("Elige al menos dos posts o dos reels futuros que no se hayan publicado")
        elif que == "aprobar":
            n = sum(ejecutar("UPDATE publicaciones SET estado='aprobada' WHERE id=? AND estado='borrador' AND ia=0"
                             " AND cuando>?", p["id"], ahora) for p in ps)
        elif que == "quitar":
            n = quitar_ids([p["id"] for p in ps if p["estado"] not in ("publicada", "publicando", "cancelada", "por_quitar")])
        else:
            raise ValueError("Acción desconocida")
    return {"n": n, "omitidas": len(set(ids)) - n}

def programar_elegidos(d):
    """Crea una publicacion por cada carpeta o archivo elegido, con su propia fecha y hora."""
    redes = [r for r in REDES if r in d["redes"]]
    if not redes:
        raise ValueError("Elige al menos una red")
    if not d["elegidos"]:
        raise ValueError("Marca al menos una carpeta o archivo")
    ms = {m["material"]: m for m in materiales(d["nombre"])}
    nuevas = []
    for e in d["elegidos"]:
        m = ms.get(e["material"])
        if not m or m["problema"]:
            raise ValueError(e["material"] + ": " + (m["problema"] if m else "ya no existe"))
        try:
            t = datetime.strptime(e["cuando"][:16], FMT)
        except ValueError:
            raise ValueError("Falta la fecha u hora de " + m["nombre"])
        if t <= datetime.now():
            raise ValueError("La fecha de " + m["nombre"] + " ya pasó")
        texto, ia = texto_para(m)
        if d.get("aprobar") and ia:
            raise ValueError(m["nombre"] + " tiene un texto escrito por la IA sin revisar. Ábrela, revísalo y guárdala antes de programarla")
        nuevas.append((d["nombre"], m["material"], m["tipo"], t.strftime(FMT), texto, ",".join(redes),
                       "aprobada" if d.get("aprobar") else "borrador", ia))
    for n in nuevas:
        ejecutar("INSERT INTO publicaciones(campana,material,tipo,cuando,texto,redes,estado,ia,manual)"
                 " VALUES(?,?,?,?,?,?,?,?,1)", *n)
    return {"n": len(nuevas), "mes": min(n[3] for n in nuevas)[:7]}

def recibir_archivo(ruta, flujo, tam):
    """Copia a la carpeta de campanas un archivo elegido en el navegador. Nunca reemplaza uno existente."""
    partes = ruta.split("/")
    if len(partes) < 2 or any(not x or x.startswith((".", "~", "_")) or re.search(r'[\\:*?"<>|]', x) for x in partes):
        raise ValueError("Nombre no permitido: " + ruta)
    f = dentro(ruta)
    if f.suffix.lower() not in IMG | VID | {".txt"}:
        raise ValueError("Tipo de archivo no permitido: " + ruta)
    tmp = DATOS / ("subida-" + uuid.uuid4().hex)
    try:
        with open(tmp, "wb") as h:
            while tam > 0:
                t = flujo.read(min(1 << 20, tam))
                if not t:
                    raise ValueError("La copia se interrumpió")
                h.write(t)
                tam -= len(t)
        if f.exists():
            return {"existia": True}
        f.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, f)
        return {"existia": False}
    finally:
        tmp.unlink(missing_ok=True)

# ---------------------------------------------------------------- redaccion con IA local (Ollama)
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
TONO = {"institucion": "Dirección Departamental de Redes Integradas de Servicios de Salud de Jalapa",
        "tono": "Institucional, claro, respetuoso y cercano. Trata a las personas de usted. Frases cortas y palabras "
                "que cualquiera entienda. Da primero la acción que la persona puede hacer. Sin alarmar ni culpar.",
        "publico": "Familias y comunidades del departamento de Jalapa, Guatemala", "evitar": "", "cierre": "",
        "hashtags": "", "largo": "Entre 40 y 80 palabras", "modelo": "gemma3:4b", "ejemplos": [], "campanas": {}}
directo = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # Ollama esta en este equipo: sin proxy
candado_ia = threading.Lock()
descarga = {"activa": False, "detalle": ""}

def tono():
    try:
        return {**TONO, **json.loads((DATOS / "tono.json").read_text("utf-8"))}
    except FileNotFoundError:
        return dict(TONO)

def guardar_tono(cambios):
    with candado:
        t = tono()
        for k, v in cambios.items():
            if k not in TONO or not isinstance(v, type(TONO[k])):
                raise ValueError("Dato no válido: " + k)
            t[k] = v.strip() if isinstance(v, str) else v
        t["ejemplos"] = [e.strip() for e in t["ejemplos"] if e.strip()][-30:]
        tmp = DATOS / "tono.tmp"
        tmp.write_text(json.dumps(t, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, DATOS / "tono.json")
    return {}

def guardar_datos_campana(d):
    c = dict(tono()["campanas"])
    c[d["nombre"]] = {"datos": d["datos"].strip(), "hashtags": d["hashtags"].strip()}
    return guardar_tono({"campanas": c})

def guardar_ejemplo(d):
    texto = sin_cierre(d["texto"], d["campana"])
    if len(texto) < 20:
        raise ValueError("El texto es muy corto para servir de ejemplo")
    ej = [e for e in tono()["ejemplos"] if e != texto]
    guardar_tono({"ejemplos": ej + [texto]})
    return {"n": min(len(ej) + 1, 30)}

def etiquetas(campana):
    t = tono()
    todas = (t["campanas"].get(campana, {}).get("hashtags", "") + " " + t["hashtags"]).replace(",", " ").split()
    return " ".join(dict.fromkeys("#" + x.lstrip("#") for x in todas if x.strip("#")))

def sin_cierre(texto, campana):
    """Quita el cierre fijo y los hashtags finales: el programa los vuelve a poner exactos."""
    cierre = tono()["cierre"]
    if cierre:
        texto = texto.replace(cierre, "")
    return re.sub(r"(\s*#[\wáéíóúñüÁÉÍÓÚÑÜ]+)+\s*$", "", texto.strip()).strip()

def instrucciones(d, con_imagen):
    t, camp = tono(), d["campana"]
    datos = t["campanas"].get(camp, {}).get("datos", "")
    actual = sin_cierre(d.get("texto", ""), camp)
    s = [f"Escribes publicaciones de Facebook e Instagram para {t['institucion']}, una institución pública de salud. "
         "Escribe en español de Guatemala.",
         f"TONO: {t['tono']}", f"PÚBLICO: {t['publico']}", f"LARGO: {t['largo']}"]
    if t["evitar"]:
        s.append(f"NO USES estas palabras o expresiones: {t['evitar']}")
    s.append("REGLAS:\n- No inventes cifras, dosis, medicamentos, teléfonos, horarios, fechas, lugares ni enlaces. "
             "Usa solo los que aparezcan en los datos oficiales, en el texto actual o en la imagen.\n"
             "- Si falta un dato, escribe de forma general y no dejes espacios para llenar.\n"
             "- No diagnostiques ni recomiendes tratamientos. Orienta a acudir al servicio de salud cuando corresponda.\n"
             "- No escribas hashtags ni despedida institucional: se agregan después.\n"
             "- Responde únicamente con el texto de la publicación, sin títulos, comillas, asteriscos ni explicaciones.")
    if t["ejemplos"]:
        s.append("EJEMPLOS APROBADOS. Imita su estilo, no copies sus datos ni su tema:\n\n" +
                 "\n\n---\n\n".join(e[:900] for e in t["ejemplos"][-3:]))
    u = [f"CAMPAÑA: {camp}", f"ARCHIVO: {Path(d['material']).stem}"]
    if datos:
        u.append("DATOS OFICIALES:\n" + datos)
    if con_imagen:
        u.append("Se adjunta el material que se va a publicar. Lee lo que dice y úsalo como contenido.")
    if actual:
        u.append("TEXTO ACTUAL:\n" + actual)
        u.append("TAREA: reescribe el texto actual sin cambiar sus datos. " + (d.get("instruccion") or "Ajústalo al tono."))
    else:
        u.append("TAREA: escribe el texto de esta publicación. " + (d.get("instruccion") or ""))
    return "\n\n".join(s), "\n\n".join(u)

def ollama(ruta, datos=None, espera=900):
    req = urllib.request.Request(OLLAMA + ruta, data=json.dumps(datos).encode() if datos else None,
                                 headers={"Content-Type": "application/json"})
    try:
        return directo.open(req, timeout=espera)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read())["error"]
        except Exception:
            msg = str(e.code)
        if e.code == 404:
            raise ValueError("Falta descargar la IA. Pulsa «Preparar la IA»")
        raise ValueError("La IA local respondió con un error: " + str(msg))
    except TimeoutError:
        raise ValueError("La IA local tardó demasiado. Prueba con un modelo más pequeño")
    except OSError:
        raise ValueError("La IA no está abierta en esta computadora. Pulsa «Preparar la IA»")

def imagenes_ia(d):
    if d.get("cuadro"):                                   # fotograma del reel, lo captura el navegador
        return [d["cuadro"].split(",")[-1]]
    salida = []
    for f in archivos_de(d["material"])[:3]:
        if f.suffix.lower() in IMG and Image:
            with Image.open(f) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((1024, 1024))
                s = io.BytesIO()
                im.save(s, "JPEG", quality=88)
            salida.append(base64.b64encode(s.getvalue()).decode())
    return salida

def limpiar(texto):
    texto = re.sub(r"<think>.*?</think>", "", texto, flags=re.S).replace("**", "").strip()
    texto = re.sub(r"^(aquí (tienes|está|va)|claro|por supuesto)[^\n]*:\s*\n+", "", texto, flags=re.I)
    return texto.strip().strip('"“”«»').strip()

def necesita_ver(d):
    """Mirar las imagenes es lo mas lento: al reescribir se parte del texto, salvo que se pida lo contrario."""
    return not sin_cierre(d.get("texto", ""), d["campana"]) or bool(
        re.search(r"im[aá]gen|foto|video|dise[ñn]o|afiche|l[aá]mina|dice", d.get("instruccion") or "", re.I))

def cuerpo_ia(mensajes, largo=0):
    # num_ctx debe ser estable: si cambia, Ollama vuelve a cargar el modelo entero
    return {"model": tono()["modelo"], "stream": True, "think": False, "keep_alive": "30m",
            "options": {"temperature": 0.6, "num_ctx": 4096 if largo < 6500 else 8192, "num_predict": 500},
            "messages": mensajes}

def calentar(d=None):
    """Abre el modelo mientras la persona mira la publicacion, para no esperar despues."""
    def abrir():
        if candado_ia.acquire(blocking=False):
            try:
                ollama("/api/chat", cuerpo_ia([]), 180).read()
            except (ValueError, OSError):
                pass
            finally:
                candado_ia.release()
    threading.Thread(target=abrir, daemon=True).start()
    return {}

def escribir(d, avisar, seguir=lambda: True):
    """Escribe el texto y va avisando: fase, texto parcial. Devuelve la propuesta y cuanto tardo cada parte."""
    imgs = imagenes_ia(d) if necesita_ver(d) else []
    sistema, usuario = instrucciones(d, bool(imgs))
    cuerpo = cuerpo_ia([{"role": "system", "content": sistema},
                        {"role": "user", "content": usuario, **({"images": imgs} if imgs else {})}], len(sistema + usuario))
    if candado_ia.locked():
        avisar({"fase": "Esperando a que termine otro texto"})
    with candado_ia:                                      # de uno en uno para no saturar el equipo
        if not seguir():
            return None
        avisar({"fase": f"Mirando {len(imgs)} imágenes" if len(imgs) > 1 else "Mirando la imagen" if imgs else "Pensando"})
        try:
            r = ollama("/api/chat", cuerpo)
        except ValueError as e:
            if "think" not in str(e).lower():
                raise
            del cuerpo["think"]
            r = ollama("/api/chat", cuerpo)
        partes, m = [], {}
        with r:                                           # al cerrarla, Ollama deja de escribir
            try:
                for linea in r:
                    if not linea.strip():
                        continue
                    m = json.loads(linea)
                    if m.get("error"):
                        raise ValueError("La IA local respondió con un error: " + str(m["error"])[:200])
                    partes.append(m.get("message", {}).get("content", ""))
                    if not seguir():
                        return None
                    avisar({"parcial": limpiar("".join(partes))})
            except (TimeoutError, OSError):
                raise ValueError("La IA local dejó de responder. Inténtalo de nuevo")
    texto = sin_cierre(limpiar("".join(partes)), d["campana"])
    if not texto or m.get("done_reason") in ("length", None):
        raise ValueError("La IA no terminó el texto. Inténtalo de nuevo o usa otro modelo")
    seg = lambda k: round(m.get(k, 0) / 1e9)
    return {"texto": "\n\n".join(x for x in (texto, tono()["cierre"], etiquetas(d["campana"])) if x),
            "tiempos": {"abrir": seg("load_duration"), "leer": seg("prompt_eval_duration"), "escribir": seg("eval_duration")}}

def redactar(d):
    """Devuelve una propuesta. No la guarda ni la aprueba."""
    return escribir(d, lambda x: None)

def dudas(texto, campana):
    """Cifras, enlaces y palabras vetadas de un texto generado que nadie ha confirmado."""
    t = tono()
    base = " ".join([t["campanas"].get(campana, {}).get("datos", ""), t["cierre"], etiquetas(campana), campana])
    patron = r"https?://\S+|www\.\S+|\d[\d.,:/-]*\d|\d"
    conocidos = set(re.findall(patron, base))
    a = []
    nuevos = [x for x in dict.fromkeys(re.findall(patron, texto)) if x not in conocidos]
    if nuevos:
        a.append("Comprueba estos datos, no están en los datos oficiales de la campaña: " + ", ".join(nuevos))
    vetadas = [x.strip() for x in re.split(r"[,;\n]", t["evitar"]) if x.strip()]
    malas = [x for x in vetadas if re.search(r"(?<!\w)" + re.escape(x) + r"(?!\w)", texto, re.I)]
    if malas:
        a.append("Contiene expresiones que pediste evitar: " + ", ".join(malas))
    return a

def texto_para(m):
    """Texto de su .txt o, si no tiene, el ultimo que se uso con ese material."""
    if m["texto"]:
        return m["texto"], 0
    r = filas("SELECT texto,ia FROM publicaciones WHERE material=? AND texto!='' ORDER BY ia,id DESC LIMIT 1", m["material"])
    return (r[0]["texto"], r[0]["ia"]) if r else ("", 0)

def guardar_generado(d):
    return {"n": ejecutar("UPDATE publicaciones SET texto=?, ia=1 WHERE material=? AND estado='borrador' AND texto=''",
                          d["texto"].strip(), d["material"])}

def estado_ia():
    try:
        with ollama("/api/tags", espera=4) as r:
            return {"ok": True, "modelos": [m["name"] for m in json.loads(r.read())["models"]], "descarga": descarga}
    except ValueError as e:
        return {"ok": False, "motivo": str(e), "modelos": [], "descarga": descarga}

def bajar_modelo(nombre):
    with ollama("/api/pull", {"model": nombre}) as r:
        for linea in r:
            e = json.loads(linea)
            if e.get("error"):
                raise ValueError(e["error"])
            if e.get("total"):
                descarga["detalle"] = f"Descargando la IA: {100 * e.get('completed', 0) // e['total']} %"
            elif e.get("status") != "success":
                descarga["detalle"] = "Preparando la IA"
    guardar_tono({"modelo": nombre})

def programa_ollama():
    """Ruta del ejecutable de Ollama, si esta instalado."""
    for p in (shutil.which("ollama"), Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
              "/Applications/Ollama.app/Contents/Resources/ollama"):
        if p and Path(p).is_file():
            return str(p)

def ollama_abierto(segundos):
    fin = time.time() + segundos
    while True:
        if estado_ia()["ok"]:
            return True
        if time.time() > fin:
            return False
        time.sleep(1)

def instalar_ollama():
    if os.name != "nt" or not shutil.which("winget"):
        raise ValueError("No pude instalar Ollama solo. Descárgalo de ollama.com/download, instálalo y vuelve a pulsar «Preparar la IA»")
    descarga["detalle"] = "Instalando Ollama. Puede tardar varios minutos"
    r = subprocess.run(["winget", "install", "-e", "--id", "Ollama.Ollama", "--silent", "--disable-interactivity",
                        "--accept-package-agreements", "--accept-source-agreements"],
                       capture_output=True, timeout=3600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode and not programa_ollama():
        raise ValueError("Windows no dejó instalar Ollama. Descárgalo de ollama.com/download o pide ayuda a informática")

def en_segundo_plano(tarea):
    with candado:
        if descarga["activa"]:
            raise ValueError("La IA ya se está preparando")
        descarga.update(activa=True, detalle="Empezando")
    def correr():
        try:
            tarea()
            descarga["detalle"] = "La IA está lista"
        except Exception as e:
            descarga["detalle"] = str(e) or type(e).__name__
        finally:
            descarga["activa"] = False
    threading.Thread(target=correr, daemon=True).start()
    return {}

def descargar_modelo(d):
    nombre = d["modelo"].strip()
    if not re.fullmatch(r"[\w.:/-]+", nombre):
        raise ValueError("Nombre de modelo no válido")
    return en_segundo_plano(lambda: bajar_modelo(nombre))

def preparar_ia(d):
    """Un solo boton: instala Ollama si falta, lo abre y descarga el modelo."""
    def tarea():
        if not ollama_abierto(0):
            if not programa_ollama():
                instalar_ollama()
            if not ollama_abierto(5):
                descarga["detalle"] = "Abriendo Ollama"
                ruta = programa_ollama()
                if ruta:
                    subprocess.Popen([ruta, "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if not ollama_abierto(60):
                    raise ValueError("Ollama está instalado, pero no abrió. Ábrelo desde el menú Inicio y vuelve a intentarlo")
        if tono()["modelo"] not in estado_ia()["modelos"]:
            bajar_modelo(tono()["modelo"])
    return en_segundo_plano(tarea)

# ---------------------------------------------------------------- textos y grupos de una campana
def archivo_texto(material):
    p = dentro(material)
    return p / "texto.txt" if p.is_dir() else p.with_suffix(".txt")

def guardar_texto_material(d):
    """Guarda el texto junto al archivo y lo pone en sus borradores que tenian el texto anterior."""
    m = next((m for m in materiales(d["material"].split("/")[0]) if m["material"] == d["material"]), None)
    if not m:
        raise ValueError("Ese material ya no existe")
    texto = d["texto"].strip()
    archivo_texto(m["material"]).write_text(texto, "utf-8")
    return {"n": ejecutar("UPDATE publicaciones SET texto=?, ia=0 WHERE material=? AND estado='borrador' AND texto IN ('',?)",
                          texto, m["material"], m["texto"])}

def quitar_pendientes(materiales_, confirmado):
    marcas = ",".join("?" * len(materiales_))
    cond = (f"material IN ({marcas}) AND (estado IN ('borrador','aprobada','publicando') OR "
            "(estado='exportada' AND cuando>strftime('%Y-%m-%dT%H:%M','now','localtime')))")
    ps = filas("SELECT id,estado FROM publicaciones WHERE " + cond, *materiales_)
    if any(p["estado"] == "publicando" for p in ps):
        raise ValueError("Una de estas imágenes se está publicando. Prueba en un minuto")
    if ps and not confirmado:
        return len(ps)
    quitar_ids([p["id"] for p in ps])
    return 0

def mover(cambios):
    """Mueve archivos y conserva su historial y sus recortes. Si uno falla, deshace los anteriores."""
    hechos = []
    try:
        for a, b in cambios:
            if b.exists():
                raise ValueError("Ya existe un archivo llamado " + b.name)
            os.rename(a, b)
            hechos.append((a, b))
    except (OSError, ValueError) as e:
        for a, b in reversed(hechos):
            os.rename(b, a)
        raise ValueError(str(e) if isinstance(e, ValueError) else "No se pudo mover un archivo. Ciérralo si está abierto en otro programa")
    for a, b in hechos:
        ejecutar("UPDATE publicaciones SET material=? WHERE material=?", rel(b), rel(a))
        ejecutar("UPDATE OR REPLACE recortes SET archivo=? WHERE archivo=?", rel(b), rel(a))
        v, n = rel(a) + "/", rel(b) + "/"                # si es carpeta, tambien lo que lleva dentro
        ejecutar("UPDATE publicaciones SET material=?||substr(material,?) WHERE substr(material,1,?)=?", n, len(v) + 1, len(v), v)
        ejecutar("UPDATE OR REPLACE recortes SET archivo=?||substr(archivo,?) WHERE substr(archivo,1,?)=?", n, len(v) + 1, len(v), v)

def agrupar(d):
    """Junta varias imagenes sueltas en una sola publicacion (carrusel), en el orden elegido."""
    camp, nombre = d["campana"], " ".join(d["nombre"].split())
    if not nombre or len(nombre) > 60 or nombre[0] in "._~" or nombre[-1] == "." or re.search(r'[\\/:*?"<>|]', nombre):
        raise ValueError("Escribe un nombre sencillo, sin signos como / : ? *")
    ms = {m["material"]: m for m in materiales(camp)}
    elegidos = list(dict.fromkeys(d["materiales"]))
    if any(x not in ms or ms[x]["tipo"] != "imagen" or ms[x]["n"] != 1 for x in elegidos):
        raise ValueError("Solo se pueden agrupar imágenes sueltas. Si ya están en un carrusel, sepáralo primero")
    if not 2 <= len(elegidos) <= 10:
        raise ValueError("Marca de 2 a 10 imágenes")
    with candado:
        carpeta = dentro(camp) / nombre
        if carpeta.exists():
            raise ValueError("Ya hay un material con ese nombre")
        n = quitar_pendientes(elegidos, d.get("confirmado"))
        if n:
            return {"pendientes": n}
        carpeta.mkdir()
        cambios = []
        for i, x in enumerate(elegidos, 1):
            f, t = archivos_de(x)[0], archivo_texto(x)
            limpio = re.sub(r"^\d\d-", "", f.name)
            cambios.append((f, carpeta / f"{i:02d}-{limpio}"))
            if t.is_file():
                cambios.append((t, carpeta / f"{i:02d}-{Path(limpio).stem}.txt"))
        try:
            mover(list(dict.fromkeys(cambios)))
        except ValueError:
            carpeta.rmdir()
            raise
        for i, x in enumerate(elegidos):                # publicaciones de una imagen que tenian su propia carpeta
            if dentro(x).is_dir():
                nueva = next(b for a, b in cambios if a.parent == dentro(x) and a.suffix.lower() in IMG)
                ejecutar("UPDATE publicaciones SET material=? WHERE material=?", rel(nueva), x)
                try:
                    dentro(x).rmdir()
                except OSError:
                    pass
        textos = list(dict.fromkeys(ms[x]["texto"] for x in elegidos))
        (carpeta / "texto.txt").write_text(textos[0] if len(textos) == 1 else "", "utf-8")
    return {"material": rel(carpeta)}

def eliminar_material(d):
    """La saca de la campana sin borrarla: queda en la carpeta _eliminadas."""
    m = next((m for m in materiales(d["material"].split("/")[0]) if m["material"] == d["material"]), None)
    if not m:
        raise ValueError("Esa publicación ya no existe")
    with candado:
        n = quitar_pendientes([m["material"]], d.get("confirmado"))
        if n:
            return {"pendientes": n}
        f, t = dentro(m["material"]), archivo_texto(m["material"])
        destino = dentro(m["material"].split("/")[0]) / "_eliminadas" / datetime.now().strftime("%Y-%m-%d %H%M%S")
        while destino.exists():
            destino = destino.with_name(destino.name + "-2")
        destino.mkdir(parents=True)
        mover([(f, destino / f.name)] + ([(t, destino / t.name)] if not f.is_dir() and t.is_file() else []))
    return {}

def renombrar(m, nombre):
    nombre = " ".join(nombre.split())
    viejo = dentro(m["material"])
    if nombre == (viejo.name if viejo.is_dir() else viejo.stem):
        return m["material"]
    if not nombre or len(nombre) > 60 or nombre[0] in "._~" or nombre[-1] == "." or re.search(r'[\\/:*?"<>|]', nombre):
        raise ValueError("Escribe un nombre sencillo, sin signos como / : ? *")
    nuevo = viejo.with_name(nombre if viejo.is_dir() else nombre + viejo.suffix)
    cambios, t = [(viejo, nuevo)], viejo.with_suffix(".txt")
    if not viejo.is_dir() and t.is_file():
        cambios.append((t, nuevo.with_suffix(".txt")))
    mover(cambios)
    return rel(nuevo)

def guardar_ficha(d):
    """Guarda una publicacion completa: nombre, texto, redes y todas sus fechas."""
    if not candado_publicar.acquire(timeout=5):
        raise ValueError("Se está publicando en este momento. Prueba en un minuto")
    try:
        with candado:
            m = next((m for m in materiales(d["material"].split("/")[0]) if m["material"] == d["material"]), None)
            if not m:
                raise ValueError("Esa publicación ya no existe")
            redes = [r for r in REDES if r in d["redes"]]
            if not redes:
                raise ValueError("Elige al menos una red")
            texto, ahora = d["texto"].strip(), datetime.now()
            vivas = {p["id"]: p for p in filas("SELECT * FROM publicaciones WHERE material=? AND estado IN "
                                               "('borrador','aprobada','error','vencida','exportada')", m["material"])
                     if p["estado"] != "exportada" or p["cuando"] > ahora.strftime(FMT)}
            cambios, vistos, horas = [], set(), set()
            for f in d["fechas"]:
                try:
                    t = datetime.strptime(f["cuando"][:16], FMT)
                except ValueError:
                    raise ValueError("Completa la fecha y la hora")
                p = vivas.get(f.get("id"))
                if f.get("id") and not p:
                    raise ValueError("Una de las fechas cambió mientras editabas. Abre la publicación de nuevo")
                cuando = t.strftime(FMT)
                if p:
                    vistos.add(p["id"])
                    if t <= ahora and cuando == p["cuando"]:
                        continue                          # ya paso: se deja como esta
                if t <= ahora:
                    raise ValueError("La fecha " + t.strftime("%d/%m/%Y %H:%M") + " ya pasó. Elige una futura")
                if cuando in horas:
                    raise ValueError("Pusiste dos veces la misma fecha y hora")
                horas.add(cuando)
                cambios.append((p, cuando, bool(f.get("borrador"))))
            if d.get("aprobar") and not cambios:
                raise ValueError("Agrega una fecha para poder programarla")
            if d.get("aprobar") and m["problema"]:
                raise ValueError(m["problema"])
            material = renombrar(m, d["nombre"])
            if texto != m["texto"]:
                archivo_texto(material).write_text(texto, "utf-8")
            quitar_ids(set(vivas) - vistos)
            avisar = 0
            for p, cuando, a_borrador in cambios:
                if p and p["enviada"]:
                    if p["estado"] == "exportada" and (p["texto"], p["cuando"], p["redes"]) == (texto, cuando, ",".join(redes)):
                        continue                          # no cambio nada
                    estado, avisar = "aprobada", avisar + 1
                elif d.get("aprobar"):
                    estado = "aprobada"
                else:
                    estado = "aprobada" if p and p["estado"] == "aprobada" and not a_borrador else "borrador"
                if p:
                    ejecutar("UPDATE publicaciones SET texto=?, cuando=?, redes=?, estado=?, ia=0, manual=1, intentos=0,"
                             " proximo=NULL, detalle='' WHERE id=?", texto, cuando, ",".join(redes), estado, p["id"])
                else:
                    ejecutar("INSERT INTO publicaciones(campana,material,tipo,cuando,texto,redes,estado,manual)"
                             " VALUES(?,?,?,?,?,?,?,1)", material.split("/")[0], material, m["tipo"], cuando, texto,
                             ",".join(redes), estado)
            return {"material": material, "avisar": avisar + len([i for i in set(vivas) - vistos if vivas[i]["enviada"]])}
    finally:
        candado_publicar.release()

def separar(d):
    """Devuelve las imagenes de un carrusel a la campana, como publicaciones sueltas."""
    carpeta = dentro(d["material"])
    if not carpeta.is_dir() or carpeta.parent.parent != CARPETA.resolve():
        raise ValueError("Ese material no es un carrusel")
    with candado:
        n = quitar_pendientes([d["material"]], d.get("confirmado"))
        if n:
            return {"pendientes": n}
        cambios = [(f, carpeta.parent / re.sub(r"^\d\d-", "", f.name)) for f in carpeta.iterdir()
                   if f.name != "texto.txt" and f.suffix.lower() in IMG | {".txt"} and not f.name.startswith(".")]
        mover([(CARPETA / a.relative_to(CARPETA.resolve()), CARPETA / b.relative_to(CARPETA.resolve())) for a, b in cambios])
        t = carpeta / "texto.txt"
        if t.is_file() and leer_texto(t):
            t.rename(carpeta.parent / f"_texto de {carpeta.name} {int(time.time())}.txt")      # no se pierde
        elif t.is_file():
            t.unlink()
        try:
            carpeta.rmdir()
        except OSError:
            pass
    return {}

# ---------------------------------------------------------------- API de Meta
class ErrorMeta(Exception):
    def __init__(self, msg, incierto=False):
        super().__init__(msg)
        self.incierto = incierto

def pedir(req, espera=90):
    try:
        with urllib.request.urlopen(req, timeout=espera) as r:
            cuerpo = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())["error"]
            msg = err.get("error_user_msg") or err.get("message") or str(err)
            if err.get("code") == 190:
                msg = "La conexión con Meta venció o fue revocada. Vuelve a conectar la cuenta. " + msg
        except Exception:
            msg = f"Meta respondió con el error {e.code}"
        raise ErrorMeta(msg, incierto=e.code >= 500)
    except (OSError, ValueError) as e:
        # No se incluye la URL: puede llevar el token.
        raise ErrorMeta(f"Sin respuesta de Meta ({type(e).__name__}). Revisa tu internet.", incierto=True)
    if isinstance(cuerpo, dict) and cuerpo.get("error"):
        raise ErrorMeta(str(cuerpo["error"].get("message", cuerpo["error"])))
    return cuerpo

def graph(ruta, token, metodo="POST", **datos):
    datos["access_token"] = token
    url, q = f"{GRAPH}/{VERSION}/{ruta}", urllib.parse.urlencode(datos).encode()
    if metodo == "GET":
        return pedir(urllib.request.Request(url + "?" + q.decode()))
    return pedir(urllib.request.Request(url, data=q, method="POST"))

def subir_foto(cfg, contenido, nombre):
    """Sube una foto SIN publicarla a la pagina y devuelve su id."""
    lim = uuid.uuid4().hex
    partes = b""
    for k, v in (("published", "false"), ("temporary", "true"), ("access_token", cfg["token"])):
        partes += f'--{lim}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    ext = ".png" if nombre.lower().endswith(".png") else ".jpg"
    partes += (f'--{lim}\r\nContent-Disposition: form-data; name="source"; filename="foto{ext}"\r\n'
               f'Content-Type: {mimetypes.types_map[ext]}\r\n\r\n').encode() + contenido + f"\r\n--{lim}--\r\n".encode()
    r = pedir(urllib.request.Request(f"{GRAPH}/{VERSION}/{cfg['pagina_id']}/photos", data=partes,
              headers={"Content-Type": "multipart/form-data; boundary=" + lim}), 300)
    return r["id"]

def subir_video(url, token, f):
    tam = f.stat().st_size
    with open(f, "rb") as h:
        r = pedir(urllib.request.Request(url, data=h, method="POST", headers={
            "Authorization": "OAuth " + token, "offset": "0", "file_size": str(tam),
            "Content-Length": str(tam), "Content-Type": "application/octet-stream"}), 1800)
    if r.get("success") is False:
        raise ErrorMeta("Meta no aceptó el video")

def publicar_fb(cfg, tipo, fs, texto, a_punto):
    pag, tok = cfg["pagina_id"], cfg["token"]
    if tipo == "reel":
        vid = graph(f"{pag}/video_reels", tok, upload_phase="start")["video_id"]
        subir_video(f"{RUPLOAD}/video-upload/{VERSION}/{vid}", tok, fs[0])
        a_punto()
        graph(f"{pag}/video_reels", tok, upload_phase="finish", video_id=vid,
              video_state="PUBLISHED", description=texto)
        return vid
    ids = [subir_foto(cfg, *preparar_foto(f, "fb")) for f in fs]
    datos = {f"attached_media[{i}]": json.dumps({"media_fbid": x}) for i, x in enumerate(ids)}
    a_punto()
    return graph(f"{pag}/feed", tok, message=texto, **datos)["id"]

def esperar_ig(cont, tok):
    limite = time.time() + 600
    while True:
        e = graph(cont, tok, "GET", fields="status_code,status")
        if e.get("status_code") == "FINISHED":
            return
        if e.get("status_code") in ("ERROR", "EXPIRED"):
            raise ErrorMeta("Instagram no pudo procesar el archivo: " + str(e.get("status", "")))
        if time.time() > limite:
            raise ErrorMeta("Instagram tardó demasiado en procesar el archivo")
        time.sleep(ESPERA)

def publicar_ig(cfg, tipo, fs, texto, a_punto):
    ig, tok = cfg.get("ig_id"), cfg["token"]
    if not ig:
        raise ErrorMeta("La página conectada no tiene una cuenta de Instagram vinculada")
    if tipo == "reel":
        cont = graph(f"{ig}/media", tok, media_type="REELS", upload_type="resumable", caption=texto)["id"]
        subir_video(f"{RUPLOAD}/ig-api-upload/{VERSION}/{cont}", tok, fs[0])
    else:
        # Instagram pide una URL publica: se usa la de la foto subida sin publicar a tu propia pagina.
        urls = []
        for f in fs:
            foto = subir_foto(cfg, *preparar_foto(f, "ig"))
            urls.append(graph(foto, tok, "GET", fields="images")["images"][0]["source"])
        if len(urls) == 1:
            cont = graph(f"{ig}/media", tok, image_url=urls[0], caption=texto)["id"]
        else:
            hijos = [graph(f"{ig}/media", tok, image_url=u, is_carousel_item="true")["id"] for u in urls]
            for h in hijos:
                esperar_ig(h, tok)
            cont = graph(f"{ig}/media", tok, media_type="CAROUSEL", children=",".join(hijos), caption=texto)["id"]
    esperar_ig(cont, tok)
    a_punto()
    return graph(f"{ig}/media_publish", tok, creation_id=cont)["id"]

# ---------------------------------------------------------------- publicador automatico
candado_publicar = threading.Lock()
NOMBRES = {"fb": "Facebook", "ig": "Instagram"}

def procesar(p):
    with candado_publicar:                       # no se actualiza el programa a media publicacion
        _procesar(p)

def _procesar(p):
    pid = p["id"]
    if not ejecutar("UPDATE publicaciones SET estado='publicando' WHERE id=? AND estado='aprobada'", pid):
        return
    p = filas("SELECT * FROM publicaciones WHERE id=?", pid)[0]     # la version mas reciente
    cfg = config()
    if p["enviada"]:                              # Metricool ya tiene una version: aqui nunca se publica
        ejecutar("UPDATE publicaciones SET estado='exportada', detalle=? WHERE id=?",
                 "El último cambio no alcanzó a enviarse. Mira en Metricool qué versión salió", pid)
        return
    if cfg["prueba"]:
        ejecutar("UPDATE publicaciones SET estado='simulada', detalle=? WHERE id=?",
                 "La fecha pasó sin exportarla a Metricool, así que no se envió", pid)
        return
    res = json.loads(p["resultados"])
    def anotar():
        ejecutar("UPDATE publicaciones SET resultados=? WHERE id=?", json.dumps(res), pid)
    intentos, errores, incierto = p["intentos"] + 1, [], False
    for red in p["redes"].split(","):
        if red == "tt":
            continue                              # TikTok solo sale por Metricool
        if res.get(red, {}).get("estado") == "ok":
            continue                                               # ya salio: no se repite
        res[red] = {"estado": "subiendo"}
        def a_punto(red=red):
            res[red] = {"estado": "enviando"}
            anotar()
        try:
            if p["campana"].upper().startswith("EJEMPLO"):
                raise ErrorMeta("Las campañas de EJEMPLO nunca se publican de verdad")
            if not cfg.get("token"):
                raise ErrorMeta("Falta conectar la cuenta de Meta")
            fs = archivos_de(p["material"])
            f = publicar_fb if red == "fb" else publicar_ig
            res[red] = {"estado": "ok", "id": f(cfg, p["tipo"], fs, p["texto"], a_punto)}
        except Exception as e:
            dudoso = res[red]["estado"] == "enviando" and not (isinstance(e, ErrorMeta) and not e.incierto)
            res[red] = {"estado": "incierto" if dudoso else "error"}
            incierto |= dudoso
            errores.append(f"{NOMBRES[red]}: {e}")
        anotar()
    if not errores:
        estado, prox = "publicada", None
    elif incierto:
        estado, prox = "revisar", None
        errores.append("No es seguro si salió. Míralo en la red antes de reintentar.")
    elif intentos < MAX_INTENTOS:
        estado, prox = "aprobada", (datetime.now() + timedelta(minutes=5 * intentos)).strftime(FMT)
        errores.append("Se reintentará solo.")
    else:
        estado, prox = "error", None
    ejecutar("UPDATE publicaciones SET estado=?, intentos=?, proximo=?, detalle=? WHERE id=?",
             estado, intentos, prox, " ".join(errores), pid)

def revisar_pendientes():
    ahora = datetime.now()
    ejecutar("UPDATE publicaciones SET estado='vencida', detalle=? WHERE estado='aprobada' AND enviada=0 AND cuando<?",
             "No salió a tiempo (programa cerrado, sin internet o en pausa).",
             (ahora - timedelta(hours=TOLERANCIA_H)).strftime(FMT))
    t = ahora.strftime(FMT)
    for p in filas("SELECT * FROM publicaciones WHERE estado='aprobada' AND cuando<=?"
                   " AND (proximo IS NULL OR proximo<=?) ORDER BY cuando", t, t):
        if config()["pausado"]:
            return
        procesar(p)

def publicador():
    if os.name == "nt":                                            # evita que Windows se suspenda solo
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    while True:
        try:
            revisar_pendientes()
            autoexportar()
            leer_estado()
            respaldo_diario()
        except Exception as e:
            print("Error del publicador:", type(e).__name__, e)
        time.sleep(CICLO)

# ---------------------------------------------------------------- exportar a Metricool
def simple(t):
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:30] or "x"

def filas_exportacion(p):
    """Una fila por envio: si el recorte es distinto en cada red, Metricool necesita dos publicaciones."""
    fs, redes = archivos_de(p["material"]), p["redes"].split(",")
    otras = [r for r in redes if r != "fb"]       # TikTok usa el mismo recorte que Instagram
    if p["tipo"] == "reel" or "fb" not in redes or not otras:
        return fs, [redes]
    iguales = all(recortes_de(rel(f)).get("fb") == recortes_de(rel(f)).get("ig") for f in fs)
    return fs, [redes] if iguales else [["fb"], otras]

def carpetas_drive():
    """Busca la carpeta de Google Drive para computadoras."""
    raices = [Path(f"{l}:/") for l in "GHIJKLMNDEF"] if os.name == "nt" else []
    for r in raices + [Path.home(), Path.home() / "Google Drive"]:
        for n in ("Mi unidad", "My Drive"):
            try:
                if (r / n).is_dir():
                    return str(r / n)
            except OSError:
                pass
    return ""

def carpeta_exportar():
    """La carpeta elegida (por ejemplo, en Google Drive) o la del programa."""
    c = config().get("exportar_a")
    return Path(c) if c else BASE / "exportaciones"

def guardar_carpeta(d):
    t = d["carpeta"].strip().strip('"')
    if t:
        c = Path(t)
        if not c.is_absolute() or not c.parent.is_dir():
            raise ValueError("No encuentro esa ubicación. Copia la ruta completa, por ejemplo G:\\Mi unidad\\Metricool DDRISS")
        try:
            c.mkdir(exist_ok=True)
            p = c / ".prueba-programador"
            p.write_text("ok")
            p.unlink()
        except OSError:
            raise ValueError("No puedo guardar archivos en esa carpeta")
    guardar_config(exportar_a=t)
    auto.update(firma=None, fallo=None, mensaje="")
    return {"carpeta": str(carpeta_exportar())}

def exportar(d):
    ini, fin = date.fromisoformat(d["inicio"]), date.fromisoformat(d["fin"])
    if fin < ini:
        raise ValueError("La fecha final es anterior a la inicial")
    if not candado_publicar.acquire(timeout=5):
        raise ValueError("Se está publicando en este momento. Prueba en unos minutos")
    try:
        estados = ("aprobada", "exportada") if d.get("repetir") else ("aprobada", "aprobada")
        ps = filas("SELECT * FROM publicaciones WHERE estado IN (?,?) AND cuando>? AND cuando>=? AND cuando<? "
                   "AND resultados='{}' AND upper(campana) NOT LIKE 'EJEMPLO%' ORDER BY cuando,id", *estados,
                   datetime.now().strftime(FMT), ini.isoformat(), (fin + timedelta(days=1)).isoformat())
        ya = {p["id"] for p in ps}                # y los cambios de lo ya enviado, sin importar el rango
        ps += [p for p in filas("SELECT * FROM publicaciones WHERE estado='aprobada' AND enviada=1 AND cuando>? ORDER BY cuando,id",
                                datetime.now().strftime(FMT)) if p["id"] not in ya]
        quitar = filas("SELECT * FROM publicaciones WHERE estado='por_quitar'")
        if not ps and not quitar:
            raise ValueError("No hay publicaciones programadas en esas fechas. Los borradores no se exportan")
        nombre = f"metricool_{ini}_a_{fin}_{datetime.now():%H%M%S}"
        raiz, en_drive = carpeta_exportar(), bool(config().get("exportar_a"))
        if en_drive and not raiz.is_dir():
            raise ValueError("No encuentro la carpeta de exportación. Revisa que Google Drive esté abierto")
        while (raiz / nombre).exists():
            nombre += "-2"
        carpeta = raiz / nombre
        (carpeta / "archivos").mkdir(parents=True)
        plan, ids, omitidas = [], [], []
        for p in quitar:
            plan.append({"accion": "quitar", "id": p["id"], "fecha": p["cuando"][:10], "hora": p["cuando"][11:16],
                         "zona": "America/Guatemala", "campana": p["campana"], "publicacion": Path(p["material"]).name,
                         "tipo": "REEL" if p["tipo"] == "reel" else "POST", "redes": [NOMBRE_MC[r] for r in p["redes"].split(",")],
                         "texto": p["texto"], "archivos": [], "avisos": [], "anterior": json.loads(p["previo"])})
        for p in ps:
            creados = []
            try:
                fs, envios = filas_exportacion(p)
                nuevas = []
                for redes in envios:
                    archivos = []
                    for i, f in enumerate(fs, 1):
                        base = f"{p['cuando'][:16].replace(':', '').replace('T', '_')}_{simple(p['campana'])}_{p['id']}_{'-'.join(redes)}_{i}"
                        if p["tipo"] == "reel":
                            destino = carpeta / "archivos" / (base + f.suffix.lower())
                            creados.append(destino)
                            shutil.copyfile(f, destino)
                        else:
                            b, n = preparar_foto(f, "fb" if redes == ["fb"] else "ig")
                            destino = carpeta / "archivos" / (base + (".png" if n.lower().endswith(".png") else ".jpg"))
                            creados.append(destino)
                            destino.write_bytes(b)
                        archivos.append("archivos/" + destino.name)
                    nuevas.append({"accion": "actualizar" if p["enviada"] else "crear", "id": p["id"], "fecha": p["cuando"][:10], "hora": p["cuando"][11:16],
                                   "zona": "America/Guatemala", "campana": p["campana"],
                                   "publicacion": Path(p["material"]).name, "tipo": "REEL" if p["tipo"] == "reel" else "POST",
                                   "redes": [NOMBRE_MC[r] for r in redes], "texto": p["texto"],
                                   "archivos": archivos, "avisos": avisos(fs, p["tipo"], p["texto"]) if "ig" in redes else [],
                                   **({"anterior": json.loads(p["previo"])} if p["enviada"] else {}),
                                   **({"portada_ms": recortes_de(rel(fs[0]))["portada"]}
                                      if p["tipo"] == "reel" and "portada" in recortes_de(rel(fs[0])) else {})})
                plan += nuevas
                ids.append((p["id"], json.dumps([envio_previo(p["cuando"], r) for r in envios])))
            except (OSError, ValueError) as e:
                for c in creados:
                    c.unlink(missing_ok=True)
                omitidas.append(f"{p['campana']} ({p['cuando'].replace('T', ' ')}): {e if isinstance(e, ValueError) else 'no se pudo copiar el archivo'}")
        if not plan:
            shutil.rmtree(carpeta, ignore_errors=True)
            raise ValueError("No se pudo exportar ninguna. " + omitidas[0])
        (carpeta / "ver_publicaciones.html").write_text(pagina_exportacion(plan), "utf-8")
        # plan.json va al final: si existe, el paquete esta completo.
        (carpeta / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), "utf-8")
        peso = sum(f.stat().st_size for f in carpeta.rglob("*") if f.is_file())
        destino = carpeta
        if not en_drive:
            destino = carpeta.with_name(carpeta.name + ".zip")
            with zipfile.ZipFile(destino, "w", zipfile.ZIP_STORED) as z:
                for f in sorted(carpeta.rglob("*")):
                    if f.is_file():
                        z.write(f, f.relative_to(carpeta).as_posix())
        with candado:
            for i, previo in ids:
                ejecutar("UPDATE publicaciones SET estado='exportada', enviada=1, previo=?, mc='{}', detalle='' WHERE id=?", previo, i)
            for p in quitar:
                ejecutar("UPDATE publicaciones SET estado='cancelada' WHERE id=? AND estado='por_quitar'", p["id"])
        return {"publicaciones": len(ids), "envios": len(plan) - len(quitar), "quitadas": len(quitar), "omitidas": omitidas, "zip": destino.name,
                "carpeta": str(carpeta.parent), "mb": round(peso / 1e6, 1),
                "avisos": sum(bool(x["avisos"]) for x in plan)}
    finally:
        candado_publicar.release()

ENLACES = re.compile(r"https://([a-z0-9-]+\.)*(facebook\.com|instagram\.com|tiktok\.com)/\S*", re.I)
ultima_lectura = [0.0]

def leer_estado(forzar=False):
    """Lee en la carpeta de Drive lo que la tarea anoto: si quedo en Metricool, si se detuvo o si ya se publico."""
    c = config()
    if not c.get("exportar_a") or (not forzar and time.time() - ultima_lectura[0] < 60):
        return
    ultima_lectura[0] = time.time()
    raiz = Path(c["exportar_a"])
    if not raiz.is_dir():
        return
    ya = {r["nombre"] for r in filas("SELECT nombre FROM leidos")}
    nuevos = [f for t in ("cargado__*.json", "parcial__*.json", "estado__*.json", "texto__*.json") for f in raiz.glob(t) if f.name not in ya]
    for f in sorted(nuevos, key=lambda f: (f.stat().st_mtime, f.name)):
        try:
            lista = json.loads(f.read_text("utf-8-sig"))["publicaciones"]
            assert isinstance(lista, list)
        except (OSError, UnicodeDecodeError):
            continue                              # Drive aun no lo termina de bajar
        except (ValueError, KeyError, TypeError, AssertionError):
            if time.time() - f.stat().st_mtime > 3600:
                ejecutar("INSERT OR IGNORE INTO leidos VALUES(?)", f.name)
            continue
        with candado:
            for e in sorted((e for e in lista if isinstance(e, dict)), key=lambda e: e.get("resultado", e.get("estado")) == "borrador"):
                (corregir_texto if f.name.startswith("texto__") else aplicar_estado)(e)      # los detenidos al final, para que se vean
            ejecutar("INSERT OR IGNORE INTO leidos VALUES(?)", f.name)

def corregir_texto(e):
    """Pone aqui el texto que ya se corrigio en Metricool. Solo si el de aqui sigue siendo el anterior."""
    limpio = lambda t: " ".join(str(t).split())
    antes, nuevo = limpio(e.get("antes") or ""), str(e.get("texto") or "").strip()
    if not antes or not nuevo or len(nuevo) > 5000 or not isinstance(e.get("id"), int):
        return
    for p in filas("SELECT * FROM publicaciones WHERE id=? AND estado NOT IN ('publicando','cancelada','por_quitar')", e["id"]):
        if limpio(p["texto"]) != antes:
            continue
        ejecutar("UPDATE publicaciones SET texto=? WHERE id=?", nuevo, p["id"])
        try:
            t = archivo_texto(p["material"])
            if t.is_file() and limpio(leer_texto(t)) == antes:
                t.write_text(nuevo, "utf-8")
        except (OSError, ValueError):
            pass

def aplicar_estado(e):
    try:
        cuando = f"{e['fecha']}T{e['hora'][:5]}"
        datetime.strptime(cuando, FMT)
        ps = filas("SELECT * FROM publicaciones WHERE id=? AND enviada=1 AND estado='exportada' AND cuando=?", int(e["id"]), cuando)
    except (KeyError, ValueError, TypeError):
        return
    if not ps:
        return                                    # ya cambio aqui: vale la siguiente respuesta
    p, est = ps[0], str(e.get("resultado") or e.get("estado") or "")
    motivo = str(e.get("motivo") or "")[:300]
    mc = {"estado": {"actualizada": "programada"}.get(est, est), "motivo": motivo, "enlaces": json.loads(p["mc"]).get("enlaces", {})}
    for red, u in (e.get("enlaces") or {}).items() if isinstance(e.get("enlaces"), dict) else []:
        if red in NOMBRE_MC.values() and isinstance(u, str) and ENLACES.fullmatch(u):
            mc["enlaces"][red] = u
    poner = lambda estado, enviada, detalle: ejecutar(
        "UPDATE publicaciones SET estado=?, enviada=?, detalle=?, mc=? WHERE id=?", estado, enviada, detalle, json.dumps(mc), p["id"])
    if mc["estado"] == "publicada":
        poner("publicada", 1, "")
    elif mc["estado"] == "error":
        poner("error", 0, "Metricool no pudo publicarla. " + motivo)
    elif mc["estado"] == "parcial":
        poner("revisar", 0, "Salió solo en algunas redes. " + motivo)
    elif mc["estado"] == "omitida":
        poner("vencida", 0, "No llegó a tiempo a Metricool. " + motivo)
    elif mc["estado"] in ("programada", "borrador"):
        poner("exportada", 1, "")
        try:                                      # la movieron en Metricool: el calendario se pone igual
            real = f"{e['fecha_real']}T{e['hora_real'][:5]}"
            datetime.strptime(real, FMT)
        except (KeyError, ValueError, TypeError):
            return
        if real != cuando:
            previo = [{**x, "fecha": real[:10], "hora": real[11:]} for x in json.loads(p["previo"])]
            ejecutar("UPDATE publicaciones SET cuando=?, previo=? WHERE id=?", real, json.dumps(previo), p["id"])

DIAS_AUTO = 7            # con cuantos dias de anticipacion se envia solo a Drive
CALMA = float(os.environ.get("PROGRAMADOR_CALMA", "600"))      # segundos sin cambios antes de enviar
auto = {"firma": None, "desde": 0.0, "fallo": None, "mensaje": ""}

def autoexportar():
    """Envia solo a la carpeta de Drive lo programado para los proximos dias, cuando ya nadie lo esta moviendo."""
    c = config()
    if not c.get("exportar_a") or not c.get("auto_exportar", True) or not c["prueba"] or c["pausado"]:
        return
    hoy = date.today()
    ps = filas("SELECT id,material,cuando,texto,redes FROM publicaciones WHERE estado='aprobada' AND resultados='{}' AND cuando>?"
               " AND cuando<? AND upper(campana) NOT LIKE 'EJEMPLO%' ORDER BY id", datetime.now().strftime(FMT),
               (hoy + timedelta(days=DIAS_AUTO + 1)).isoformat())
    # los cambios de algo ya enviado se avisan aunque su nueva fecha este lejos
    lejos = filas("SELECT id,material,cuando,texto,redes FROM publicaciones WHERE estado='aprobada' AND enviada=1 AND cuando>=?"
                  " ORDER BY id", (hoy + timedelta(days=DIAS_AUTO + 1)).isoformat())
    ps += lejos + filas("SELECT id,estado FROM publicaciones WHERE estado='por_quitar' ORDER BY id")
    firma = json.dumps(ps)
    if not ps or firma == auto["fallo"]:
        return
    if firma != auto["firma"]:
        auto.update(firma=firma, desde=time.time())
        return
    if time.time() - auto["desde"] < CALMA:
        return
    try:
        r = exportar({"inicio": hoy.isoformat(), "fin": (hoy + timedelta(days=DIAS_AUTO)).isoformat()})
        auto["mensaje"] = ("No se pudo enviar: " + "; ".join(r["omitidas"])) if r["omitidas"] else ""
    except ValueError as e:
        auto.update(fallo=firma, mensaje="No se pudo enviar a Drive: " + str(e))

def pagina_exportacion(plan):
    e, partes = _html.escape, []
    for x in plan:
        medios = "".join(f'<video controls preload="metadata" src="{e(a)}"></video>' if x["tipo"] == "REEL"
                         else f'<img alt="" loading="lazy" src="{e(a)}">' for a in x["archivos"])
        if x["accion"] == "quitar":
            partes.append(f"<section><h2>Quitar de Metricool</h2><p>{e(x['campana'])}: {e(x['publicacion'])}, "
                          f"{e(x['fecha'])} a las {e(x['hora'])}</p></section>")
            continue
        if x["accion"] == "actualizar":
            partes.append("<p class='a'>La siguiente ya está en Metricool: cámbiala allá, no la crees de nuevo.</p>")
        partes.append(f"<section><h2>{e(x['fecha'])} a las {e(x['hora'])}</h2><p>{e(x['campana'])}: {e(x['publicacion'])}. "
                      f"{'Reel' if x['tipo'] == 'REEL' else 'Post'} en {e(' y '.join(r.capitalize() for r in x['redes']))}</p>"
                      + "".join(f'<p class="a">{e(a)}</p>' for a in x["avisos"])
                      + f"<div>{medios}</div><textarea readonly rows='6'>{e(x['texto'])}</textarea><button>Copiar texto</button>"
                      f"<p class='n'>{e(', '.join(x['archivos']))}</p></section>")
    return ("<!DOCTYPE html><html lang='es'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            "<title>Publicaciones para Metricool</title><style>body{font:16px/1.5 'Segoe UI',sans-serif;color:#142957;background:#f4f7fb;"
            "max-width:820px;margin:auto;padding:24px}section{background:#fff;border-left:5px solid #1f96d2;padding:16px 20px;margin:0 0 18px}"
            "h2{margin:0;font-size:19px}p{margin:4px 0 10px}div{display:flex;gap:8px;overflow:auto}img,video{height:220px}"
            "textarea{width:100%;box-sizing:border-box;margin:12px 0 6px;font:inherit;padding:8px}button{font:inherit;padding:6px 14px}"
            ".a{color:#a8330f}.n{color:#53648a;font-size:13px;overflow-wrap:anywhere}</style><h1>Publicaciones para Metricool</h1>"
            + "".join(partes) + "<script>document.querySelectorAll('button').forEach(b=>b.onclick=()=>{"
            "b.previousElementSibling.select();document.execCommand('copy');b.textContent='Copiado'})</script></html>")

def abrir_exportaciones(d):
    c = carpeta_exportar()
    try:
        c.mkdir(exist_ok=True)
    except OSError:
        raise ValueError("No encuentro la carpeta de exportación")
    if os.name == "nt":
        os.startfile(c)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(c)])
    return {}

# ---------------------------------------------------------------- copias de respaldo
respaldo = {"activo": False, "detalle": "", "mensaje": "", "dia": ""}
DIARIO = DATOS / "respaldos" / "diario"

def raiz_respaldo():
    c = config().get("respaldo_a")
    return Path(c) / "Respaldo del programador" if c else None

def zip_datos(destino):
    """Calendario, textos, recortes y tono. Nunca la clave de la cuenta."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATOS / ("respaldo-" + uuid.uuid4().hex)
    parcial = destino.with_suffix(".tmp")
    try:
        with candado:
            o, d = bd(), sqlite3.connect(tmp)
            try:
                o.backup(d)
            finally:
                o.close()
                d.close()
            conf = {k: v for k, v in config().items() if k != "token"}
            t = json.dumps(tono(), ensure_ascii=False)
        with zipfile.ZipFile(parcial, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp, "programador.db")
            z.writestr("tono.json", t)
            z.writestr("config.json", json.dumps(conf, ensure_ascii=False))
        os.replace(parcial, destino)
    finally:
        tmp.unlink(missing_ok=True)
        parcial.unlink(missing_ok=True)

def conservar(carpeta, cuantos):
    for f in sorted(carpeta.glob("20*.zip"))[:-cuantos]:
        f.unlink(missing_ok=True)

def igual(a, b):
    try:
        x, y = a.stat(), b.stat()
    except OSError:
        return False
    return x.st_size == y.st_size and abs(x.st_mtime - y.st_mtime) <= 2.5

def copiar_seguro(a, b):
    b.parent.mkdir(parents=True, exist_ok=True)
    tmp = b.with_name(b.name + ".copiando")
    try:
        shutil.copy2(a, tmp)
        os.replace(tmp, b)
    finally:
        tmp.unlink(missing_ok=True)

def hacer_respaldo():
    zip_datos(DIARIO / f"{date.today()}.zip")
    conservar(DIARIO, 14)
    raiz = raiz_respaldo()
    if not raiz:
        return
    if not raiz.parent.is_dir():
        raise ValueError("No encuentro la carpeta de respaldo. Conecta la memoria o el disco")
    faltan = [f for f in CARPETA.rglob("*") if f.is_file() and not igual(f, raiz / "campanas" / f.relative_to(CARPETA))]
    total = sum(f.stat().st_size for f in faltan)
    if shutil.disk_usage(raiz.parent).free < total + 200_000_000:
        raise ValueError(f"No hay espacio en la carpeta de respaldo: faltan {total / 1e9:.1f} GB por copiar")
    for i, f in enumerate(faltan, 1):
        respaldo["detalle"] = f"Copiando archivo {i} de {len(faltan)}"
        if f.is_file():
            copiar_seguro(f, raiz / "campanas" / f.relative_to(CARPETA))
    zip_datos(raiz / "datos" / f"{datetime.now():%Y-%m-%d_%H%M}.zip")
    conservar(raiz / "datos", 30)
    guardar_config(ultimo_respaldo=datetime.now().strftime(FMT))

def en_respaldo(tarea, listo):
    with candado:
        if respaldo["activo"]:
            raise ValueError("Ya hay una copia en curso")
        respaldo.update(activo=True, detalle="Empezando")
    def correr():
        try:
            tarea()
            respaldo.update(detalle=listo, mensaje="")
        except Exception as e:
            t = str(e) if isinstance(e, ValueError) else "No se pudo completar la copia. Revisa el espacio y que el disco siga conectado"
            respaldo.update(detalle=t, mensaje="Copia de respaldo: " + t)
        finally:
            respaldo["activo"] = False
    threading.Thread(target=correr, daemon=True).start()
    return {}

def respaldo_diario():
    hoy = str(date.today())
    if respaldo["dia"] != hoy and not respaldo["activo"]:
        respaldo["dia"] = hoy
        en_respaldo(hacer_respaldo, "Copia al día")

def carpeta_respaldo(d):
    t = d["carpeta"].strip().strip('"')
    if t:
        c = Path(t)
        if not c.is_absolute() or not c.is_dir():
            raise ValueError("No encuentro esa carpeta. Copia la ruta completa, por ejemplo E:\\Respaldo")
        r, base = c.resolve(), BASE.resolve()
        if r == base or base in r.parents:
            raise ValueError("Elige una carpeta fuera del programa, de preferencia en otro disco o memoria")
        exp = config().get("exportar_a")
        if exp and (r == Path(exp).resolve() or Path(exp).resolve() in r.parents):
            raise ValueError("Esa carpeta de Drive se puede ver con un enlace. Elige otra para el respaldo")
    guardar_config(respaldo_a=t)
    return en_respaldo(hacer_respaldo, "Copia al día") if t else {}

def copias():
    r, raiz = [], raiz_respaldo()
    for origen, c in (("externa", raiz / "datos" if raiz else None), ("interna", DIARIO)):
        if c and c.is_dir():
            r += [{"origen": origen, "nombre": f.name} for f in sorted(c.glob("*.zip"), reverse=True)]
    return r

def estado_respaldo():
    c = config()
    return {"carpeta": c.get("respaldo_a", ""), "ultimo": c.get("ultimo_respaldo", ""), "activo": respaldo["activo"],
            "detalle": respaldo["detalle"], "copias": copias()}

def restaurar(d):
    if not any(x["origen"] == d["origen"] and x["nombre"] == d["nombre"] for x in copias()):
        raise ValueError("Esa copia ya no existe")
    raiz = raiz_respaldo()
    origen = (raiz / "datos" if d["origen"] == "externa" else DIARIO) / d["nombre"]
    def tarea():
        tmp = DATOS / ("restaurar-" + uuid.uuid4().hex)
        try:
            with zipfile.ZipFile(origen) as z:
                tmp.write_bytes(z.read("programador.db"))
                nuevo_tono = json.loads(z.read("tono.json"))
            o = sqlite3.connect(tmp)
            try:
                if o.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or not o.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE name='publicaciones'").fetchone()[0]:
                    raise ValueError("Esa copia está dañada. No se cambió nada")
                zip_datos(DIARIO / f"antes-de-restaurar_{datetime.now():%Y-%m-%d_%H%M%S}.zip")
                if not candado_publicar.acquire(timeout=30):
                    raise ValueError("Se está publicando en este momento. Prueba en unos minutos")
                try:
                    with candado:
                        v = bd()
                        try:
                            o.backup(v)
                        finally:
                            v.close()
                        guardar_tono({k: x for k, x in nuevo_tono.items() if k in TONO})
                        preparar()
                finally:
                    candado_publicar.release()
            finally:
                o.close()
        except (zipfile.BadZipFile, KeyError, sqlite3.DatabaseError):
            raise ValueError("Esa copia está dañada. No se cambió nada")
        finally:
            tmp.unlink(missing_ok=True)
        if raiz and (raiz / "campanas").is_dir():         # solo repone lo que falta
            for f in (raiz / "campanas").rglob("*"):
                b = CARPETA / f.relative_to(raiz / "campanas")
                if f.is_file() and not f.name.endswith(".copiando") and not b.exists():
                    respaldo["detalle"] = "Reponiendo archivos"
                    copiar_seguro(f, b)
        auto.update(firma=None, fallo=None)
        leer_estado(forzar=True)
    return en_respaldo(tarea, "Restaurado")

# ---------------------------------------------------------------- actualizaciones
CRUDO = os.environ.get("ACTUALIZAR_URL", "https://raw.githubusercontent.com")
ACTUALIZABLES = {"programador.py", "interfaz.html", "logo-blanco.png", "LEEME.txt"}   # nunca campanas ni datos
REINICIAR = 42                                    # iniciar.bat vuelve a abrir el programa con este codigo
novedad = {"version": None, "novedades": "", "error": ""}

def bajar(repo, nombre):
    req = urllib.request.Request(f"{CRUDO}/{repo}/main/{nombre}", headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        b = r.read(20_000_001)
    if len(b) > 20_000_000:
        raise ValueError("Archivo demasiado grande")
    return b

def buscar_actualizacion():
    """Consulta el repositorio. Devuelve el manifiesto solo si hay una version mas nueva."""
    repo = config().get("repo")
    if not repo:
        return None
    try:
        m = json.loads(bajar(repo, "version.json"))
        v, archivos = int(m["version"]), m["archivos"]
        if not {"programador.py", "interfaz.html"} <= set(archivos) <= ACTUALIZABLES:
            raise ValueError("La lista de archivos no es válida")
    except urllib.error.HTTPError as e:
        novedad.update(version=None, error="No encuentro version.json en ese repositorio. Revisa el nombre y que sea público"
                       if e.code == 404 else f"GitHub respondió con el error {e.code}")
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        novedad.update(version=None, error=str(e) if type(e) is ValueError else
                       "No se pudo consultar GitHub. Revisa tu internet o si la red de la oficina lo bloquea. Detalle: "
                       + str(getattr(e, "reason", None) or type(e).__name__)[:200])
        return None
    novedad.update(version=v if v > PROGRAMA else None, novedades=str(m.get("novedades", ""))[:600], error="")
    return m if v > PROGRAMA else None

def instalar_actualizacion(m):
    """Descarga, comprueba y reemplaza. Si algo falla, queda la version que ya funcionaba."""
    repo, tmp = config()["repo"], Path(tempfile.mkdtemp(prefix="nueva-", dir=DATOS))
    try:
        for n, huella in m["archivos"].items():
            b = bajar(repo, n)
            if hashlib.sha256(b).hexdigest() != huella:
                raise ValueError("La descarga llegó incompleta o aún se está publicando. Prueba en unos minutos")
            (tmp / n).write_bytes(b)
        # La version nueva debe poder abrirse con una COPIA de tus datos antes de reemplazar nada.
        prueba = tmp / "prueba"
        (prueba / "datos").mkdir(parents=True)
        with candado:
            for n in ("programador.db", "config.json", "tono.json"):
                if (DATOS / n).is_file():
                    shutil.copy2(DATOS / n, prueba / "datos" / n)
        r = subprocess.run([sys.executable, str(tmp / "programador.py"), "--comprobar"], capture_output=True, timeout=90,
                           env={**os.environ, "PROGRAMADOR_DIR": str(prueba)})
        if r.returncode or r.stdout.split()[-2:] != [b"VERSION", str(m["version"]).encode()]:
            raise ValueError("La versión nueva no pasó la comprobación, así que no se instaló")
        respaldo = DATOS / "respaldos" / f"version-{PROGRAMA}"
        respaldo.mkdir(parents=True, exist_ok=True)
        for n in ACTUALIZABLES:
            if (AQUI / n).is_file():
                shutil.copy2(AQUI / n, respaldo / n)
        if (DATOS / "programador.db").is_file():
            with candado:
                shutil.copy2(DATOS / "programador.db", respaldo / "programador.db")
        try:
            for n in m["archivos"]:
                os.replace(tmp / n, AQUI / n)
        except OSError:
            for n in m["archivos"]:
                if (respaldo / n).is_file():
                    shutil.copy2(respaldo / n, AQUI / n)
            raise ValueError("No se pudieron reemplazar los archivos. Sigue la versión anterior")
    except subprocess.TimeoutExpired:
        raise ValueError("La versión nueva no respondió, así que no se instaló")
    except OSError:
        raise ValueError("No se pudo descargar la versión nueva. Revisa tu internet")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def actualizar_ahora(d):
    if descarga["activa"]:
        raise ValueError("Espera a que la IA termine de prepararse")
    m = buscar_actualizacion()
    if not m:
        raise ValueError(novedad["error"] or "Ya tienes la versión más reciente")
    if not candado_publicar.acquire(timeout=5):
        raise ValueError("Se está publicando en este momento. Prueba en unos minutos")
    try:
        instalar_actualizacion(m)
    except BaseException:
        candado_publicar.release()
        raise
    # El candado queda tomado: nada se publica entre el reemplazo y el reinicio.
    solo = bool(os.environ.get("PROGRAMADOR_LANZADOR"))
    threading.Timer(1.0, lambda: os._exit(REINICIAR)).start()
    return {"version": m["version"], "solo": solo}

def guardar_repo(d):
    r = re.sub(r"^https?://(www\.)?github\.com/", "", d["repo"].strip()).strip("/")
    r = r[:-4] if r.endswith(".git") else r
    if r and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", r):
        raise ValueError("Escribe el repositorio como usuario/nombre")
    guardar_config(repo=r, auto=bool(d["auto"]))
    novedad.update(version=None, novedades="", error="")
    buscar_actualizacion()
    return estado_version()

def estado_version():
    c = config()
    return {"actual": PROGRAMA, "repo": c.get("repo", ""), "auto": c.get("auto", True), **novedad}

def vigilar_versiones():
    while True:
        time.sleep(6 * 3600)
        try:
            buscar_actualizacion()
        except Exception as e:
            print("No se pudo buscar actualizaciones:", type(e).__name__)

# ---------------------------------------------------------------- acciones de la interfaz
paginas_temporales = []

def ver_mes(mes):
    a, m = map(int, mes.split("-"))
    d1 = date(a, m, 1)
    ini = d1 - timedelta(days=(d1.weekday() + 1) % 7)
    sig = date(a + m // 12, m % 12 + 1, 1)
    fin = sig + timedelta(days=(7 - (sig.weekday() + 1) % 7) % 7)    # exclusivo
    fechas = {}
    if (BASE / "fechas.csv").is_file():
        for l in leer_texto(BASE / "fechas.csv").splitlines():
            c = re.split(r"[;,]", l, maxsplit=1)
            if len(c) == 2 and re.fullmatch(r"\d\d-\d\d", c[0].strip()):
                fechas.setdefault(c[0].strip(), []).append(c[1].strip())
    dias, d = [], ini
    while d < fin:
        dias.append({"fecha": d.isoformat(), "se": semana_epi(d), "delmes": d.month == m,
                     "fechas": fechas.get(d.strftime("%m-%d"), [])})
        d += timedelta(days=1)
    pubs = filas("SELECT * FROM publicaciones WHERE cuando>=? AND cuando<? AND estado NOT IN ('cancelada','por_quitar') ORDER BY cuando,id",
                 ini.isoformat(), fin.isoformat())
    for p in pubs:
        p["redes"] = p["redes"].split(",")
        p["resultados"], p["mc"] = json.loads(p["resultados"]), json.loads(p["mc"])
        try:
            fs = archivos_de(p["material"])
            p["archivos"], p["avisos"] = [rel(f) for f in fs], avisos(fs, p["tipo"], p["texto"])
        except (ValueError, OSError) as e:
            p["archivos"], p["avisos"] = [], [str(e)]
        if p["ia"] and p["estado"] == "borrador":
            p["avisos"] = ["Texto generado con IA: revísalo antes de aprobar"] + dudas(p["texto"], p["campana"]) + p["avisos"]
    c = config()
    atencion = filas("SELECT id,campana,cuando,estado,detalle FROM publicaciones WHERE estado IN "
                     "('error','revisar','vencida') ORDER BY cuando DESC LIMIT 50")
    return {"hoy": date.today().isoformat(), "dias": dias, "pubs": pubs, "atencion": atencion,
            "borradores": filas("SELECT COUNT(*) n FROM publicaciones WHERE estado='borrador'")[0]["n"],
            "config": {"prueba": c["prueba"], "pausado": c["pausado"], "conectado": bool(c.get("token")),
                       "pagina": c.get("pagina"), "ig": c.get("ig")}, "version": estado_version(), "auto": {"activo": bool(c.get("exportar_a")) and c.get("auto_exportar", True), "dias": DIAS_AUTO,
                                                    "mensaje": auto["mensaje"]}, "respaldo": {"mensaje": respaldo["mensaje"]}, "carpeta": str(CARPETA)}

def accion_publicacion(d):
    p = filas("SELECT * FROM publicaciones WHERE id=?", int(d["id"]))
    if not p:
        raise ValueError("Esa publicación ya no existe")
    p, que = p[0], d["accion"]
    if p["estado"] == "publicando":
        raise ValueError("Se está publicando en este momento")
    if que == "marcar_publicada":
        n = ejecutar("UPDATE publicaciones SET estado='publicada', detalle='Confirmada a mano' "
                     "WHERE id=? AND estado='revisar'", p["id"])
    elif p["estado"] == "publicada":
        raise ValueError("Ya está publicada: los cambios se hacen en la red social")
    elif que == "cancelar":
        n = quitar_ids([p["id"]])
    elif que in ("guardar", "aprobar", "ahora"):
        cuando = datetime.now().strftime(FMT) if que == "ahora" else d["cuando"][:16]
        datetime.strptime(cuando, FMT)
        redes = [r for r in REDES if r in d["redes"]]
        if not redes:
            raise ValueError("Elige al menos una red")
        if que == "aprobar" and datetime.strptime(cuando, FMT) < datetime.now() - timedelta(minutes=2):
            raise ValueError("Esa hora ya pasó. Elige una futura o usa «Publicar ahora»")
        estado = "borrador" if que == "guardar" and not p["enviada"] else "aprobada"
        ia = int(que == "guardar" and bool(p["ia"] or d.get("ia")))       # aprobar cuenta como revision
        n = ejecutar("UPDATE publicaciones SET texto=?, cuando=?, redes=?, estado=?, intentos=0, proximo=NULL, manual=1,"
                     " detalle='', ia=? WHERE id=? AND estado=?",
                     d["texto"].strip(), cuando, ",".join(redes), estado, ia, p["id"], p["estado"])
        if n and estado == "aprobada":       # el mismo texto en otras fechas ya quedo revisado
            ejecutar("UPDATE publicaciones SET ia=0 WHERE material=? AND texto=?", p["material"], d["texto"].strip())
    else:
        raise ValueError("Acción desconocida")
    if not n:
        raise ValueError("La publicación cambió mientras la editabas. Ábrela de nuevo")
    return {}

def conectar(d):
    """Cambia el token corto por uno de larga duracion y lista las paginas. El secreto no se guarda."""
    global paginas_temporales
    r = graph("oauth/access_token", d["token"].strip(), "GET", grant_type="fb_exchange_token",
              client_id=d["app_id"].strip(), client_secret=d["secreto"].strip(), fb_exchange_token=d["token"].strip())
    r = graph("me/accounts", r["access_token"], "GET", limit=100,
              fields="id,name,access_token,instagram_business_account{id,username}")
    paginas_temporales = r.get("data", [])
    if not paginas_temporales:
        raise ValueError("Meta no devolvió ninguna página. Revisa los permisos y que hayas elegido la página al autorizar")
    return {"paginas": [{"id": x["id"], "nombre": x["name"],
                         "ig": x.get("instagram_business_account", {}).get("username")} for x in paginas_temporales]}

def elegir_pagina(d):
    global paginas_temporales
    x = next(x for x in paginas_temporales if x["id"] == d["id"])
    ig = x.get("instagram_business_account", {})
    guardar_config(pagina_id=x["id"], pagina=x["name"], token=x["access_token"],
                   ig_id=ig.get("id"), ig=ig.get("username"))
    paginas_temporales = []
    return {}

def aprobar_todo(d):
    ahora = datetime.now().strftime(FMT)
    return {"n": ejecutar("UPDATE publicaciones SET estado='aprobada' WHERE estado='borrador' AND ia=0 AND cuando>? "
                          "AND substr(cuando,1,7)=?", ahora, d["mes"])}

def ajustes(d):
    if d.get("prueba") is False and not config().get("token"):
        raise ValueError("Primero conecta la cuenta de Meta")
    guardar_config(**{k: bool(d[k]) for k in ("prueba", "pausado", "auto_exportar") if k in d})
    auto.update(firma=None, fallo=None)
    return {}

RUTAS = {"/api/generar": lambda d: generar(d["nombre"], d["regla"]), "/api/publicacion": accion_publicacion,
         "/api/elegidos": programar_elegidos, "/api/campana": crear_campana, "/api/repo": guardar_repo,
         "/api/actualizar": actualizar_ahora, "/api/grupo": accion_grupo, "/api/recortes": guardar_recortes,
         "/api/texto": redactar, "/api/generado": guardar_generado, "/api/tono": guardar_tono, "/api/ejemplo": guardar_ejemplo,
         "/api/datos": guardar_datos_campana, "/api/modelo": descargar_modelo, "/api/preparar": preparar_ia,
         "/api/texto_material": guardar_texto_material, "/api/agrupar": agrupar, "/api/separar": separar, "/api/calentar": calentar, "/api/portada": guardar_portada, "/api/restaurar": restaurar,
         "/api/respaldo": carpeta_respaldo, "/api/respaldar": lambda d: en_respaldo(hacer_respaldo, "Copia al día"), "/api/ficha": guardar_ficha, "/api/exportar": exportar, "/api/carpeta": guardar_carpeta, "/api/abrir": abrir_exportaciones, "/api/eliminar": eliminar_material,
         "/api/dudas": lambda d: {"dudas": dudas(d["texto"], d["campana"])},
         "/api/instruccion": lambda d: {"texto": "\n\n".join(instrucciones(d, True))},
         "/api/aprobar": aprobar_todo, "/api/ajustes": ajustes, "/api/conectar": conectar, "/api/pagina": elegir_pagina}

class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def permitido(self):
        # Solo esta computadora: bloquea otras paginas web que intenten hablarle al programa.
        ok = self.headers.get("Host") in (f"127.0.0.1:{PUERTO}", f"localhost:{PUERTO}")
        if not ok:
            self.send_error(403)
        return ok

    def json(self, o, cod=200):
        b = json.dumps(o, ensure_ascii=False).encode()
        self.send_response(cod)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self.permitido():
            return
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        try:
            if u.path == "/":
                b = (AQUI / "interfaz.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/api/mes":
                self.json(ver_mes(q["mes"]))
            elif u.path == "/api/campanas":
                self.json(lista_campanas())
            elif u.path == "/api/tono":
                self.json(tono())
            elif u.path == "/api/carpeta":
                self.json({"elegida": config().get("exportar_a", ""), "carpeta": str(carpeta_exportar()), "drive": carpetas_drive()})
            elif u.path == "/api/respaldo":
                self.json(estado_respaldo())
            elif u.path == "/api/ia":
                self.json(estado_ia())
            elif u.path == "/logo-blanco.png":
                b = (AQUI / u.path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/api/recortes":
                self.json({rel(f): recortes_de(rel(f)) for f in archivos_de(q["material"])})
            elif u.path == "/media" and q.get("red") in ("fb", "ig"):
                b, nombre = preparar_foto(dentro(q["p"]), q["red"])
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(nombre)[0] or "image/jpeg")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
            elif u.path == "/media":
                self.media(dentro(q["p"]))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionError):
            pass
        except Exception as e:
            self.json({"error": str(e)}, 400)

    def media(self, f):
        if f.suffix.lower() not in IMG | VID or not f.is_file():
            return self.send_error(404)
        tam = f.stat().st_size
        a, b, cod = 0, tam - 1, 200
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if m and int(m[1]) < tam:
            a, b, cod = int(m[1]), min(int(m[2] or tam - 1), tam - 1), 206
        self.send_response(cod)
        self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if cod == 206:
            self.send_header("Content-Range", f"bytes {a}-{b}/{tam}")
        self.end_headers()
        with open(f, "rb") as h:
            h.seek(a)
            falta = b - a + 1
            while falta > 0:
                t = h.read(min(262144, falta))
                if not t:
                    break
                self.wfile.write(t)
                falta -= len(t)

    def escribir_vivo(self, d):
        """Manda el texto linea por linea mientras la IA lo escribe. Si la persona lo detiene, se corta."""
        cola, vivo = queue.Queue(), threading.Event()
        vivo.set()
        def trabajo():
            try:
                cola.put({"listo": escribir(d, cola.put, vivo.is_set)})
            except (ValueError, OSError) as e:
                cola.put({"fallo": str(e)})
            except Exception as e:
                cola.put({"fallo": f"Error inesperado: {type(e).__name__} {e}"})
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        threading.Thread(target=trabajo, daemon=True).start()
        try:
            while True:
                try:
                    x = cola.get(timeout=1)
                except queue.Empty:
                    x = {}                                # latido: asi se nota si cerraron la pagina
                self.wfile.write(json.dumps(x).encode() + b"\n")
                self.wfile.flush()
                if "listo" in x or "fallo" in x:
                    return
        except OSError:
            pass
        finally:
            vivo.clear()

    def do_POST(self):
        if not self.permitido():
            return
        u = urllib.parse.urlparse(self.path)
        if self.headers.get("X-Programador") != "1" or (u.path not in RUTAS and u.path not in ("/api/subir", "/api/escribir")):
            return self.send_error(403)
        try:
            if u.path == "/api/subir":
                self.close_connection = True
                return self.json(recibir_archivo(dict(urllib.parse.parse_qsl(u.query))["ruta"], self.rfile,
                                                 int(self.headers["Content-Length"])))
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if u.path == "/api/escribir":
                return self.escribir_vivo(d)
            self.json(RUTAS[self.path](d))
        except (ValueError, ErrorMeta) as e:
            self.json({"error": str(e)}, 400)
        except Exception as e:
            self.json({"error": f"Error inesperado: {type(e).__name__} {e}"}, 500)

class Servidor(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"      # en Windows permitiria abrir el programa dos veces
    daemon_threads = True

def quien_es(puerto):
    """Carpeta del programador que responde en ese puerto, o None si es otro programa o nadie."""
    try:
        with directo.open(f"http://127.0.0.1:{puerto}/api/mes?mes=2026-01", timeout=4) as r:
            d = json.loads(r.read())
            return d["carpeta"] if "dias" in d and "pubs" in d else None
    except Exception:
        return None

def abrir_servidor():
    """Devuelve (servidor, puerto). Si este mismo programa ya esta abierto, el servidor es None."""
    global PUERTO
    try:
        ultimo = int((DATOS / "puerto.txt").read_text())
    except (OSError, ValueError):
        ultimo = None
    if os.environ.get("PROGRAMADOR_PUERTO"):
        puertos = [PUERTO]
    else:
        puertos = list(dict.fromkeys(([ultimo] if ultimo else []) + list(range(8917, 8937))))
        for p in [ultimo, 8765]:                 # 8765 es el puerto de las versiones anteriores
            if p and quien_es(p) == str(CARPETA):
                return None, p
    for p in puertos:
        try:
            s = Servidor(("127.0.0.1", p), Web)
        except OSError:
            if quien_es(p) == str(CARPETA):
                return None, p
            continue
        PUERTO = p
        DATOS.mkdir(parents=True, exist_ok=True)
        (DATOS / "puerto.txt").write_text(str(p))
        return s, ultimo
    raise SystemExit("No encontre un puerto libre para abrir el programa")

def main():
    if "--comprobar" in sys.argv:                 # lo usa el actualizador antes de reemplazar archivos
        preparar()
        config(), tono(), ver_mes(date.today().isoformat()[:7])
        if b"</html>" not in (AQUI / "interfaz.html").read_bytes():
            sys.exit(1)
        print("VERSION", PROGRAMA)
        return
    s, anterior = abrir_servidor()
    if s is None:
        url = f"http://127.0.0.1:{anterior}"
        print("El programa ya estaba abierto. Abriendo", url)
        webbrowser.open(url)
        return
    url = f"http://127.0.0.1:{PUERTO}"
    preparar()
    try:
        nueva = buscar_actualizacion()
        if nueva and config().get("auto", True) and os.environ.get("PROGRAMADOR_LANZADOR"):
            print("Instalando la version", nueva["version"], "...")
            instalar_actualizacion(nueva)
            s.server_close()
            sys.exit(REINICIAR + 1)               # 43: reabrir y mostrar el navegador
    except Exception as e:                        # sin actualizacion tambien se trabaja
        novedad["error"] = str(e)
        print("No se instalo la actualizacion:", e)
    threading.Thread(target=publicador, daemon=True).start()
    threading.Thread(target=vigilar_versiones, daemon=True).start()
    print("Programador de campanas funcionando en", url)
    print("Deja esta ventana abierta: si la cierras, no se publica nada.")
    if "--sin-navegador" not in sys.argv and not (os.environ.get("PROGRAMADOR_LANZADOR") == "reinicio" and anterior == PUERTO):
        webbrowser.open(url)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
