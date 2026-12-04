"""Corrige por cómo SUENAN las palabras de cirugía mal escritas (4-dic-2026, pedido del Dr.).

Casos reales: «cenos», «sirugia», «devantamiento de cenos», «inplantes», «pecsia», «umentarmela», «avdomen».
Se compara la «clave fonética» de cada palabra (c/s/z iguales, v=b, sin h, qu=k, g suave=j…) con un vocabulario
de cirugía. Palabras cortas: solo si suenan igual. Largas: se admite una letra de diferencia (dos si es muy larga).
El texto corregido es el que lee el bot; en MedFiles queda guardado lo que escribió la persona.
"""
import re
import unicodedata

# Nombres de cirugías y partes del cuerpo: se corrigen aunque tengan una letra de diferencia («mamopastia», «adomen»)
_NOMBRES = [
    'seno', 'senos', 'cirugía', 'cirugías', 'operación', 'operaciones', 'mamoplastia', 'mastopexia', 'pexia',
    'implante', 'implantes', 'prótesis', 'liposucción', 'lipoescultura', 'lipo', 'abdominoplastia', 'abdomen',
    'glúteos', 'glúteo', 'levantamiento', 'aumento', 'aumentos', 'reducción', 'explantación', 'explante',
    'lipotransferencia', 'transferencia', 'ginecomastia', 'rinoplastia', 'blefaroplastia', 'otoplastia',
    'cicatriz', 'cicatrices', 'valoración', 'asesoría', 'financiación', 'busto', 'cintura', 'silueta',
    'papada', 'mamas', 'pezón', 'pezones', 'recuperación', 'incapacidad', 'celulitis', 'flacidez', 'valor', 'realce',
]
# Verbos y palabras con muchas formas: solo si SUENAN igual («umentar», «lebantarlos», «realsar»), sin letra de diferencia
_EXACTAS = [
    'aumentar', 'aumentarme', 'aumentármelos', 'aumentármela', 'aumentarlos', 'aumentarlas', 'aumentan',
    'levantar', 'levantarme', 'levantarlos', 'levantarlas', 'levantármelos', 'reducir', 'reducirme', 'reducirlos',
    'explantar', 'explantarme', 'realzar', 'flácidos', 'flácidas', 'flácido', 'flácida', 'operarme', 'operar',
]
# Formas que no se parecen al sonido pero que la gente usa
_ALIAS = {'desplantarme': 'explantarme', 'desplantar': 'explantar', 'desimplantarme': 'explantarme', 'umentar': 'aumentar'}


def _sin_tildes(t):
    return ''.join(c for c in unicodedata.normalize('NFD', t) if unicodedata.category(c) != 'Mn')


def clave(palabra):
    """Clave fonética del español de Colombia (seseo, b=v, h muda…)."""
    t = _sin_tildes((palabra or '').lower())
    t = t.replace('ch', '#').replace('h', '').replace('#', 'ch')
    t = t.replace('qu', 'k').replace('ll', 'y').replace('w', 'u').replace('v', 'b')
    t = re.sub(r'c(?=[ei])', 's', t)
    t = re.sub(r'g(?=[ei])', 'j', t)
    t = t.replace('x', 'ks').replace('c', 'k').replace('z', 's')
    return re.sub(r'(.)\1+', r'\1', t)


def _distancia(a, b, tope):
    """Levenshtein con corte (devuelve tope+1 si se pasa)."""
    if abs(len(a) - len(b)) > tope:
        return tope + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > tope:
            return tope + 1
        prev = cur
    return prev[-1]


_CLAVES = {}        # clave → palabra (nombres + exactas)
_CLAVES_NOMBRES = {}
for _w in _NOMBRES:
    _CLAVES.setdefault(clave(_w), _w)
    _CLAVES_NOMBRES.setdefault(clave(_w), _w)
for _w in _EXACTAS:
    _CLAVES.setdefault(clave(_w), _w)


def _corregir_palabra(p):
    if len(p) < 4 or not p.isalpha():
        return p
    alias = _ALIAS.get(_sin_tildes(p.lower()))
    if alias:
        return alias.capitalize() if p[0].isupper() else alias
    if re.match(r'umentar', p, re.I):   # «umentarmela», «umentarlos» → le falta la a
        return ('A' if p[0].isupper() else 'a') + p.lower()
    k = clave(p)
    bien = _CLAVES.get(k)
    if not bien and len(p) >= 6:
        tope = 2 if len(p) >= 11 else 1
        mejor = None
        for kk, w in _CLAVES_NOMBRES.items():
            d = _distancia(k, kk, tope)
            if d <= tope and (mejor is None or d < mejor[0]):
                mejor = (d, w)
        bien = mejor[1] if mejor else None
    if not bien or _sin_tildes(bien.lower()) == _sin_tildes(p.lower()):
        return p   # ya estaba bien (o solo le faltaba la tilde): se deja como lo escribió
    return bien.capitalize() if p[0].isupper() else bien


def corregir_cirugias(texto):
    """«Mis cenos muy caídos» → «Mis senos muy caídos». Solo toca palabras de cirugía."""
    if not texto:
        return texto
    return re.sub(r'[^\W\d_]+', lambda m: _corregir_palabra(m.group(0)), texto)
