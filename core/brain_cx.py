"""BrainCX — bot conversacional de Cirugía Plástica (Centro de Atención del
Dr. Giovanni Fuentes).

Atiende el WhatsApp de cirugías del Dr. Gio (y el Instagram cirugía vía
api/webhook-ig-cx.py). No agenda: orienta con mensajes cortos y, cuando el
paciente deja sus datos y escoge asesoría virtual gratuita o valoración con
el Dr., envía el lead a MedFiles (CRM → Nuevo) y avisa a la asesora.
Guion aprobado: consultorio-app/docs/guion-bot-cirugias.md (2026-09-30).

Env vars esperadas:
  ANTHROPIC_API_KEY
  SUPABASE_URL, SUPABASE_ANON_KEY          (historial conversaciones_440)
  WHAPI_TOKEN     (canal por defecto)  / WHAPI_TOKEN_CX (opcional, canal cirugía)
  WHAPI_URL
  MEDFILES_URL          (default https://medfiles.drgiovannifuentes.com)
  MEDFILES_BOT_CLAVE    (header X-Clave para /api/entrada/bot; sin ella no se
                         envían leads ni se consulta la pausa)
  ASESORA_MEDFILES_TEL  (WhatsApp de la asesora para el aviso de nuevo lead;
                         vacío → sin aviso, MedFiles ya asigna el lead)
  CX_LEGACY_CRM=1       (opcional) re-activa la escritura al CRM viejo
                         (leads_comerciales + push CORE440). Por defecto OFF.
"""
import os, json, re, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime as _dt, timezone as _tz, timedelta as _td
from core.whapi import WhapiClient
from core.alerta_ia import revisar_error_ia
from core.instagram import InstagramClient
from core.fichas_cx import FICHAS, expandir_fichas, bloque_precio, pide_precio, _PIE as _PIE_FICHA
from core.pasos_cx import decidir_paso, instruccion_paso, aplicar_paso, clave_de as _clave_vend, zona_a_orientar as _zona_vend

# Detección de mensajes "solo emojis" (👍😊🙏❤️✅, etc.).
_EMOJI_ONLY_RE_CX = re.compile(
    r'^[\s\.\,\!\?'
    r'⌀-⏿─-➿⬀-⯿'
    r'\U0001F300-\U0001FAFF\U0001F600-\U0001F64F'
    r'\U0001F680-\U0001F6FF\U0001F900-\U0001F9FF'
    r'‍️]+$'
)

def _is_emoji_only_cx(s: str) -> bool:
    if not s: return False
    if not _EMOJI_ONLY_RE_CX.match(s): return False
    return any(ord(c) > 0x2000 for c in s)

_BROWSER_UA = 'Mozilla/5.0 (compatible; BOT440-CX/1.0; +https://440clinic.com)'
# Supabase rechaza la clave secreta si el User-Agent parece de navegador: a la base va uno de servidor
_SB_UA = 'BOT440-CX/1.0 (servidor)'

# ── MedFiles (nuevo destino de leads) ───────────────────────────────────────
_MEDFILES_DEFAULT_URL = 'https://medfiles.drgiovannifuentes.com'
# CRM viejo (leads_comerciales + push CORE440) — desactivado por defecto.
_LEGACY_CRM = os.environ.get('CX_LEGACY_CRM', '').strip() == '1'
# Promo vigente: "10 cupos con precio especial" — 10 de liposucción y 10 de mamoplastia de aumento, por lo que
# queda del año, para quien tenga indicación y cumpla los requisitos. El precio NO lo dice el bot: la asesora
# contacta a la persona y le dice si cumple. Flujo (10-nov-2026): 1) escoge lipo o mamoplastia, 2) deja nombre
# y ciudad, 3) se crea el lead con la pauta "Promo 10 cupos · <cirugía>" y se le dice que la asesora la contactará.
# (La promo vieja "Mamoplastia todo incluido $18M" se suspendió el 4-nov-2026.)
_PROMO_HASTA = '2026-12-31'   # último día (hora Colombia); después el bot deja de mencionarla
_PAUTA_MAMO_KW = (
    # (23-nov, Dr.) Solo el texto del ANUNCIO de los cupos (o «quiero mi cupo») mete a la persona en el flujo de la promo.
    # «¿tienen promoción?», «descuento», «precio especial» escritos por su cuenta van por la información general
    # (si preguntan por la promo, la IA igual la confirma; ver PROMO VIGENTE en el prompt).
    '10 cupos', 'diez cupos', 'uno de los cupos', 'los 10 cupos', 'mi cupo', 'un cupo', 'el cupo',
)
_PAUTA_MAMO_LABEL = 'Promo 10 cupos'
_PROMO_PREGUNTA = '¿Cuál te interesa?'
_PROMO_PREGUNTAS = (_PROMO_PREGUNTA, '¿Cuál de las dos te interesa?')   # la vieja (antes del 23-nov), para chats abiertos
# Menú de la promo (23-nov): se ofrece también hacerse las dos, con descuento adicional (el valor lo da la asesora)
_PROMO_MENU = "1️⃣ *Liposucción*\n2️⃣ *Mamoplastia de aumento*\n3️⃣ *Las dos* (con *descuento adicional* 🎁)"
_PROMO_ESCRIBE = "Escribe *1*, *2* o *3* 😊"
_PROMO_PEDIDO = 'cumples los requisitos para el *precio especial*'
_PROMO_LIPO, _PROMO_MAMO = 'Liposucción', 'Mamoplastia de aumento'
# 23-nov-2026 (pedido del Dr.): apenas escoge la cirugía, el bot le manda de una vez la imagen de la promo (con el
# precio) para que no dependa de que la asesora la llame. Es la versión «-bot» de la imagen del botón «Enviar promo»:
# en vez de «Escríbenos: QUIERO MI CUPO» dice «Déjanos tus datos: APARTA TU CUPO» (una sola instrucción).
_PROMO_IMG = {
    _PROMO_LIPO: 'https://medfiles.drgiovannifuentes.com/promo/10-cupos-liposuccion-bot.png',
    _PROMO_MAMO: 'https://medfiles.drgiovannifuentes.com/promo/10-cupos-mamoplastia-bot.png',
}
_PROMO_PRECIO = {
    _PROMO_LIPO: '*Liposucción*: *$17.000.000* · incluye cirugía, clínica, anestesiólogo, póliza de complicaciones, faja posquirúrgica y postoperatorios',
    _PROMO_MAMO: '*Mamoplastia de aumento*: *$15.000.000* · incluye cirugía, clínica, anestesiólogo, prótesis mamarias, póliza de complicaciones, brasier posquirúrgico y postoperatorios',
}
# Lo que da tranquilidad (pedido del Dr., 23-nov): va con el pedido de datos, justo después de la imagen.
# Clínica y anestesiólogo SÍ están incluidos en el precio especial (confirmado por el Dr.).
_PROMO_VENTAJAS = (
    "Con el Dr. Gio te operas con tranquilidad:\n"
    "✅ *Clínicas habilitadas* y *anestesiólogo certificado*, incluidos en el precio\n"
    "✅ *Póliza de complicaciones* incluida\n"
    "✅ *Acompañamiento en tu recuperación*, con tus postoperatorios incluidos\n"
    "✅ *Más de 10 años de experiencia*\n"
    "💳 *Planes de financiación* con Finanmed"
)
# Lipo + mamoplastia juntas: descuento adicional (pedido del Dr., 23-nov). El bot NO dice el valor: lo da la asesora.
_PROMO_COMBO = "🎁 Como te interesan *las dos*, tienes un *descuento adicional* por hacerte ambas. Tu coordinadora de cirugía plástica te da el valor 😊"
_PROMO_MARCA_IMG = '📸 Imagen promo 10 cupos'
# «QUIERO MI CUPO» (lo que pide la imagen): la persona está caliente → MedFiles la marca 🔥 y la pone primero
_RE_QUIERO_CUPO = re.compile(r'quiero\s+(mi|un|el|ese|uno de los|1)?\s*cupo(?!s)', re.I)


def _promo_lista(eleccion):
    """'Liposucción' | 'Mamoplastia de aumento' | lista | 'Liposucción y Mamoplastia de aumento' → lista de cirugías de la promo."""
    if isinstance(eleccion, list):
        return [e for e in eleccion if e in _PROMO_IMG]
    return [e for e in (_PROMO_LIPO, _PROMO_MAMO) if e.lower() in (eleccion or '').lower()]


_NO_NOMBRE = re.compile(r'\b(quiero|cuanto|cuesta|precio|valor|hola|buen[oa]s?|gracias|como|donde|cuando|info|informacion|'
                        r'cupos?|si|no|ok|listo|dale|claro|bien|vale|pago|tengo|soy de|vivo|necesito|puedo|me interesa|'
                        r'ya|que|cual|porque|por que|las dos|ambas|uno|dos|millones?|mil|pesos|pero|audio|foto|imagen|'
                        r'ano|otro|otra|despues|luego|mes|meses|semana|bebe|hij[oa]s?|tiempo|ahora|momento|manana|tambien|todavia|aun|'
                        # (13-dic, caso «Perdón presencial» → «¡Perfecto, Perdón!»)
                        r'perdon|disculp\w*|presencial|virtual|perfecto|excelente|genial|asesoria|valoracion|consulta)\b'
                        # (25-nov) nacionalidades: «Soy mexicana» no es un nombre
                        r'|\b(mexican[oa]s?|colombian[oa]s?|venezolan[oa]s?|panamen[oa]s?|peruan[oa]s?|ecuatorian[oa]s?|chilen[oa]s?|'
                        r'argentin[oa]s?|espanol[a]?|american[oa]s?|estadounidense|dominican[oa]s?|costarricense|cuban[oa]s?|'
                        r'puertorriquen[oa]s?|guatemaltec[oa]s?|honduren[oa]s?|salvadoren[oa]s?|nicaraguense|boliviano?a?|paraguay[oa]s?|'
                        r'uruguay[oa]s?|extranjer[oa]s?|latin[oa]s?|real|anuncio)\b'
                        r'|\b(lipo|mamo|mama|seno|busto|pecho|cirug|abdom|financ|credit|interes|promo|descuent|implant|protes)', re.I)


def _nombre_promo(texto):
    """Si el mensaje es su nombre (lo que se le pidió), devuelve (nombre, correo, resto); si no, None.
    Acepta «Ana Ruiz», «ana ruiz, anaruiz@gmail.com», «Ana Ruiz Barranquilla»… pero no preguntas ni frases."""
    t = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', texto or '').strip()
    if not t or '?' in t or len(t) > 160:
        return None
    # «Nombre: Paola Vargas» / «Nombre;paola vargas» (25-nov)
    t = re.sub(r'^(mi\s+)?nombre(\s+completo)?\s*[:;=\-]\s*', '', t, flags=re.I).strip()
    em = re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', t)
    sin_em = (t[:em.start()] + ' ' + t[em.end():]) if em else t
    partes = [x.strip() for x in re.split(r'[,\n;]+', sin_em) if x.strip()]
    if not partes:
        return None
    cand = re.sub(r'^(mi nombre es|me llamo|soy)\s+', '', partes[0], flags=re.I).strip(' .')
    pal = cand.split()
    if not (1 <= len(pal) <= 7) or not all(re.fullmatch(r"[A-Za-zÁÉÍÓÚÑÜáéíóúñü'.-]+", w) for w in pal):
        return None
    if _NO_NOMBRE.search(_sin_tildes(cand)):
        return None
    # La primera palabra no puede ser una palabra suelta del chat («De», «En», «Mis»…); «de la Rosa» en medio sí vale
    if len(pal[0].strip('.')) < 2 or _sin_tildes(pal[0]).lower() in ('de', 'del', 'la', 'el', 'en', 'por', 'mis', 'mas', 'yo', 'mama', 'para', 'con', 'un', 'una',
                                                                   'y', 'o', 'e', 'pues', 'entonces', 'osea', 'es'):
        return None
    return (' '.join(w[:1].upper() + w[1:].lower() for w in pal), em.group(0) if em else '', ', '.join(partes[1:]))


def _quiere_cupo(texto):
    return bool(_RE_QUIERO_CUPO.search(_sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', texto or ''))))


_RE_OTRA_CX = re.compile(r'(quit|kit)\w*\s+(\w+\s+){0,3}\w*(sen|bust|pech|mama|implante|protesis)|(\w*engo|son|estan)\s+(\w+\s+){0,2}(mu[iy]|demasiado|bastante)\s+grandes?\b|reduc|reduz|sin poner|no (quiero|me) (que me )?(pongan|aument)|sin aument|pexia|levant|caid|explant|retir|cambio de (implante|protesis)|abdomin|glute|bbl|ginecom|sin (implante|protesis)|realce|maxtopex|'
                         r'blefar|papada|otoplast|rino|lifting|brazo')
# (14-dic, caso Ana Zuleni) «para kitar seseno… lo tengo mui grande» = reducción, no aumento.
# (12-dic, Dr.) Otra parte del cuerpo que no es lipo ni senos (caso oreja rota por arete): la persona vino por la pauta
# pero pregunta por otra cosa → se suelta la promo y se le responde lo suyo. Solo cuenta si NO habla también de lipo/senos.
_RE_OTRA_ZONA = re.compile(r'oreja|lobulo|arete|nariz|parpado|\bojos\b|ojeras|bolsas (de los|debajo)|labios?\b|cicatri|lunar|verruga|quiste|lipoma|'
                           r'botox|toxina|relleno|hialuronic|menton|pomulo|cejas?\b|frente\b|cuello|vagin|labioplast|ninfoplast|bichect|'
                           r'hernia|ombligo|cara\b|rostro|facial|piel de la cara|manchas')
_RE_LIPO_MAMO = re.compile(r'lipo|grasa|abdomen|barriga|cintura|mamo|seno|busto|pecho|mama|implante|aumento')


def _es_otra_cx(t):
    """t sin tildes: pide otra cirugía (reducción, pexia…) u otra parte del cuerpo que no es lipo ni senos."""
    return bool(_RE_OTRA_CX.search(t) or (_RE_OTRA_ZONA.search(t) and not _RE_LIPO_MAMO.search(t)))


def _promo_otra_cx(history, text=''):
    """Vino por la promo pero pide OTRA cirugía (reducción, pexia, abdominoplastia…) y no escogió lipo ni mamoplastia de
    aumento: el texto de lo que pidió; '' si no. Esa persona va por el flujo general (asesoría / valoración), sin la promo."""
    # Lo que pide AHORA (aunque antes haya escogido un cupo): «me puede cotizar reducción de senos» (24-nov, caso Delfa)
    ahora = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or ''))
    if ahora and _es_otra_cx(ahora):
        return (text or '').strip()[:80]
    if _promo_de_historial(history) not in (None, ''):
        return ''
    textos = [m.get('content') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)] + [text or '']
    for t in textos:
        tt = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', t or ''))
        if _es_otra_cx(tt):
            return (t or '').strip()[:80]
    return ''


def _promo_eleccion(texto):
    """Qué escogió entre los cupos: 'Liposucción', 'Mamoplastia de aumento', ambas (lista) o None."""
    t = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', texto or ''))
    # Otra cirugía (reducción, pexia, explante…) o una pregunta larga: NO es escoger del menú de la promo; responde la IA
    # (23-nov: «me gustaría una reducción de seno, cuánto cuesta» se tomó como mamoplastia de aumento)
    if _es_otra_cx(t):
        return None
    if len(t) > 30 and re.search(r'cuanto|donde|como|cuesta|precio|valor|ubicad|queda', t):
        return None
    lipo = bool(re.search(r'(^|\D)1(\D|$)|1️⃣|lipo|grasa|abdomen|cintura|la primera', t))
    mamo = bool(re.search(r'(^|\D)2(\D|$)|2️⃣|mamo|seno|busto|pecho|mama|implante|aumento|la segunda', t))
    # «las dos», «ambas», «1 y 2», «las 2»: quiere las dos (antes el bot no lo entendía y se salía de la promo)
    if (lipo and mamo) or re.search(r'\b(las|los) (dos|2)\b|\bambas?\b|\bambos\b|1 y 2|1 y el 2|(^|\D)3(\D|$)|3️⃣', t):
        return [_PROMO_LIPO, _PROMO_MAMO]
    return _PROMO_LIPO if lipo else _PROMO_MAMO if mamo else None


_RE_ABONAR = re.compile(r'(ir|irla|irlo|voy|puedo|podria|se puede|uno puede)\s+(\w+\s+){0,2}(pagando|abonando)|abon(ar|o|os|ando)\b|'
                        r'pagar(la|lo)? (por partes|a cuotas|en cuotas|poco a poco|de a poco|mensual)|por cuotas|en cuotas|'
                        r'separar (la )?fecha|plan de (pagos?|abonos?|ahorro)|ahorrar para|ir ahorrando', re.I)


def _promo_de_historial(history):
    """Si la conversación es de la promo de los cupos: la(s) cirugía(s) que escogió ('' si aún no escoge); None si no."""
    bots = [m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
    if not any(any(q in b for q in _PROMO_PREGUNTAS) or _PROMO_PEDIDO in b for b in bots):
        return None
    for b in reversed(bots):
        m = re.search(r'precio especial\* de (?:tu )?\*([^*]+)\*', b)
        if _PROMO_PEDIDO in b and m:
            p = m.group(1).strip()
            return p[:1].upper() + p[1:]
    return ''

# Mensajes de otros bots o de empresas (no son pacientes): el bot no les contesta (regla del Dr., 4-nov)
_RE_BOT_EMPRESA = re.compile(
    r"(soy (tbot|un bot|un asistente virtual|el asistente virtual|la asistente virtual|tu agente)"
    r"|mensaje autom[aá]tico|respuesta autom[aá]tica|este n[uú]mero (no|solo) (recibe|es para)"
    r"|gracias por (comunicarte|contactarte|escribir) (con|a) (el|la|nuestr)"
    r"|(nuestro|el) horario de atenci[oó]n es|en breve (un asesor|te atenderemos|nos comunicaremos|te responderemos)"
    r"|equipo comercial de|agente de viajes|somos una (empresa|agencia)|soy \w+,? del equipo (de|comercial)"
    r"|(te|le) (escribo|escribimos|contacto|contactamos) (de|desde) (la empresa|una agencia|el equipo de)"
    r"|ofrecemos (servicios|soluciones)|servicios de marketing|aumentar (tus|sus) ventas"
    r"|^\W*en qu[eé] (te|le) (puedo|podemos) ayudar\W*$)", re.I)


def es_bot_o_empresa(texto):
    t = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', texto or '').strip()
    return bool(t) and bool(_RE_BOT_EMPRESA.search(t))


# Fotos de resultados (MedFiles → Herramientas de ventas → Resultados y confianza), por procedimiento
FOTO_PATRON = {
    'mamoplastia_aumento': 'mamoplastia de aumento',
    'blefaroplastia': 'blefaroplastia',
    'pexia': '^\\s*pexia',   # (4-dic) no «Cambio de implantes con pexia»: a quien pregunta por levantarlos
    'reduccion': 'reducci[oó]n|reduccion',
    'explantacion': 'explantaci[oó]n|explantacion|retiro de implantes',
    'cambio_implantes': 'cambio de implantes|cambio implantes',
    'lipoescultura': 'lipoescultura 360',
    'lipotransferencia': 'lipotransferencia|bbl',
    'abdominoplastia': 'abdominoplastia',
    'lipoabdominoplastia': 'lipoabdominoplastia',
    'miniabdominoplastia': 'miniabdominoplastia',
    'ginecomastia': 'ginecomastia',
    'mommy_makeover': 'abdominoplastia|pexia|mamoplastia',
}


def _promo_activa():
    """True mientras la promo de los 10 cupos está vigente (hasta _PROMO_HASTA, hora Colombia)."""
    hoy = (_dt.now(_tz.utc) - _td(hours=5)).date().isoformat()
    return hoy <= _PROMO_HASTA


PROMO_BIENVENIDA = (
    "¡Hola! 💙 Bienvenida al *Centro de Atención del Dr. Giovanni Fuentes*, *cirujano plástico certificado*, "
    "miembro de la *Sociedad Colombiana de Cirugía Plástica, Estética y Reconstructiva*. Te atiende su asistente virtual 🤖\n\n"
    "¡Sí! Por lo que queda del año tenemos *10 cupos con precio especial* ✨ para:\n"
    + _PROMO_MENU + "\n\n"
    "El precio especial es para las personas que *tengan indicación y cumplan los requisitos* para la cirugía 💙\n\n"
    + _PROMO_PREGUNTA + " " + _PROMO_ESCRIBE
)

# ── PAUTA SENOS (11-nov-2026): "¡Hola! información sobre cirugía de senos" → el Dr. como experto en cirugía mamaria ──
_SENOS_KW = ('cirugia de senos', 'cirugia de seno', 'cirugia mamaria', 'informacion sobre cirugia de senos')
_SENOS_PREGUNTA = 'te gustaría mejorar de tus senos?'
_INTER_KW = ('operarme en colombia', 'operarme en barranquilla', 'cirugia en colombia')   # pauta internacional (21-nov-2026)
_SENOS_FOTOS = True    # fotos de resultados en la pauta de senos (si no hay de esa cirugía, sale sin fotos)
SENOS_BIENVENIDA = (
    "¡Hola! 💙 Bienvenida al *Centro de Atención del Dr. Giovanni Fuentes*, *cirujano plástico certificado*, "
    "miembro de la *Sociedad Colombiana de Cirugía Plástica, Estética y Reconstructiva* y *experto en cirugía mamaria "
    "estructural avanzada*. Te atiende su asistente virtual 🤖\n\n"
    "Con gusto te doy información sobre *cirugía de senos* ✨ ¿Qué " + _SENOS_PREGUNTA + "\n"
    "1️⃣ *Aumentar el tamaño* (mamoplastia de aumento)\n"
    "2️⃣ *Levantarlos* (pexia mamaria, con o sin implantes)\n"
    "3️⃣ *Reducirlos* (mamoplastia de reducción, con o sin implantes)\n"
    "4️⃣ *Cambiar mis implantes*\n"
    "5️⃣ *Retirar mis implantes* (explantación)\n\n"
    "Escribe el número 😊"
)
SENOS_EXPERTO = {
    'mamoplastia_aumento': ('Mamoplastia de aumento',
        "El Dr. Gio no escoge el implante solo por el tamaño que quieres: mide tu tórax y tus tejidos para encontrar el "
        "*tamaño justo para tu cuerpo*, de modo que el implante quede *bien cubierto por tus propios tejidos* y *se mantenga "
        "en su lugar* sin descender con el tiempo ✨ El resultado: senos *proporcionados, naturales y duraderos* 💙"),
    'pexia': ('Pexia mamaria',
        "En muchos levantamientos solo se quita piel y se sube el pezón, y con el tiempo el seno *se vuelve a caer* 😔\n\n"
        "El Dr. Gio hace un *Levantamiento Estructural con Brasier Interno Biológico*: con *tus propios tejidos* crea un "
        "soporte que sostiene el seno *por dentro* (con o sin implantes), para que tu resultado sea *firme, natural y duradero* ✨\n\n"
        "👙 *Levantamiento en L: sin cicatriz en el escote.* Cuando tu caso lo permite, el Dr. Gio usa esta técnica para que "
        "puedas lucir tus escotes *sin marcas* 💙"),
    'reduccion': ('Mamoplastia de reducción',
        "En la reducción, el Dr. Gio no solo quita volumen: con su técnica de *Brasier Interno Biológico* usa *tus propios "
        "tejidos* para sostener el seno por dentro (con o sin implantes) y darle una forma *firme y bonita que se mantiene*, "
        "aliviando el peso en tu espalda y cuello ✨\n\n"
        "👙 *Reducción en L: sin cicatriz en el escote.* Cuando tu caso lo permite, el Dr. Gio usa esta técnica para que "
        "puedas lucir tus escotes *sin marcas* 💙"),
    'cambio_implantes': ('Cambio de implantes',
        "Cuando un implante se ha movido, endurecido o el seno se ha caído, no basta con cambiarlo: el Dr. Gio *corrige la "
        "estructura del seno por dentro* y, cuando hace falta, hace un *Brasier Interno Biológico* con tus propios tejidos "
        "para un resultado *estable y natural* ✨"),
    'explantacion': ('Explantación mamaria',
        "Retirar los implantes no es solo sacarlos: si no se trabaja el seno por dentro, puede quedar *vacío o caído* 😔\n\n"
        "El Dr. Gio retira tus implantes y *reconstruye la estructura del seno* con *tus propios tejidos* y, cuando hace "
        "falta, con su *Brasier Interno Biológico*, para que tus senos queden *firmes y naturales*, sin implantes ✨"),
}


def _senos_eleccion(texto):
    """Qué escogió en el menú de senos: clave de SENOS_EXPERTO o None."""
    t = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', texto or ''))
    if re.search(r'(^|\D)5(\D|$)|5️⃣|retir|sacar|quitar|explant|la quinta', t):
        return 'explantacion'
    if re.search(r'(^|\D)4(\D|$)|4️⃣|cambi\w* (de |mis |los )?(implante|protesis)|la cuarta', t):
        return 'cambio_implantes'
    if re.search(r'(^|\D)3(\D|$)|3️⃣|reduc|reducir|muy grandes|la tercera', t):
        return 'reduccion'
    if re.search(r'(^|\D)2(\D|$)|2️⃣|levant|pexia|caid|subir|la segunda', t):
        return 'pexia'
    if re.search(r'(^|\D)1(\D|$)|1️⃣|aument|agrandar|mas grandes|implante|la primera', t):
        return 'mamoplastia_aumento'
    return None


def _senos_de_historial(history):
    """Pauta de senos: la cirugía escogida ('' si aún no escoge); None si la conversación no es de esa pauta."""
    bots = [m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
    if not any(_SENOS_PREGUNTA in b for b in bots):
        return None
    for b in reversed(bots):
        for _k, (_nom, _txt) in SENOS_EXPERTO.items():
            if _txt[:60] in b:
                return _nom
    return ''


SENOS_EXPERTO_TXT = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━
CIRUGÍA MAMARIA ESTRUCTURAL (el Dr. Gio es experto)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
→ Brasier Interno Biológico: con los propios tejidos de la paciente se crea un
  soporte que sostiene el seno por dentro (pexia y reducción, con o sin
  implantes; cambio de implantes y explantación cuando hace falta), para que el
  resultado dure y el seno no se vuelva a caer rápido.
→ Malla GalaFLEX: malla/andamio de P4HB, 100% reabsorbible (el cuerpo la
  reabsorbe en unos 18 a 24 meses) mientras el tejido propio crece en ella y forma
  un soporte natural. Se usa cuando el caso lo necesita (sobre todo en
  levantamientos). No interfiere con mamografías ni ecografías.
  Si preguntan el costo: "Sí, la malla GalaFLEX tiene un costo adicional;
  nuestra coordinadora de cirugía plástica te explica el valor según tu caso." NUNCA des un valor.
  NO digas que deja el tejido "X veces más fuerte" ni prometas que es permanente.
→ Levantamiento/reducción en L: cicatriz alrededor de la areola, vertical y una
  pequeña en el surco, SIN cicatriz hacia el escote. Se usa cuando el caso lo
  permite; el Dr. define la técnica en la valoración.
"""

PROMO_CUPOS_TXT = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━
PROMO VIGENTE: 10 CUPOS CON PRECIO ESPECIAL (por lo que queda del año)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
El Dr. Gio tiene *10 cupos de liposucción* y *10 cupos de mamoplastia de
aumento* con *precio especial* por lo que queda del año, en todas nuestras
ciudades, para las personas que *tengan indicación y cumplan los requisitos*.
→ Si preguntan por los cupos, la promo, el precio especial o un descuento:
  confirma la promo y pregunta cuál de las dos le interesa (liposucción o
  mamoplastia de aumento). Cuando escoja, pide su *nombre completo* (correo y ciudad, opcionales).
→ Al dejar los datos: "Una de nuestras coordinadoras de cirugía plástica te contactará en breve y te
  dirá si cumples los requisitos para el precio especial."
→ Precio especial (23-nov-2026, ya va en la imagen que el bot le manda al
  escoger): *Liposucción $17.000.000 con todo incluido* (cirugía, clínica, anestesiólogo,
  póliza de complicaciones, faja posquirúrgica y postoperatorios) ·
  *Mamoplastia de aumento $15.000.000* (cirugía, clínica, anestesiólogo,
  prótesis mamarias, póliza de complicaciones, brasier posquirúrgico y
  postoperatorios). Cirugías hasta el 31 de diciembre. Se opera en
  clínicas habilitadas con anestesiólogo certificado. Lo que incluye es
  SOLO lo de la imagen (más clínica y anestesiólogo): no digas que incluye
  alojamiento, sede de recuperación, transporte ni nada más.
  Es el mismo valor de siempre pero con todo incluido: no digas «normalmente…».
  Hay planes de financiación con Finanmed (sujeta a aprobación de crédito).
  Si pregunta el precio, dilo así, siempre con "aplica si tienes la
  indicación médica y cumples los requisitos". No inventes otros valores,
  porcentajes de descuento ni precios de otras cirugías.
→ Si quiere liposucción Y mamoplastia de aumento: hay un *descuento
  adicional* por hacerse las dos. NO digas el valor ni el porcentaje: lo
  da la coordinadora.
→ Si escribe "QUIERO MI CUPO": pide los datos que falten (nombre completo
  y ciudad) para que la coordinadora la llame.
→ NO confirmes que ya tiene un cupo ni que cumple: eso lo dice la coordinadora.
→ Solo aplica a liposucción y mamoplastia de aumento. Para otros
  procedimientos di que esta promo es solo para esas dos cirugías.
→ En el NOTIFY: interes: asesoria · pauta: Promo 10 cupos · [cirugía].
"""


def _sin_tildes(s: str) -> str:
    s = (s or '').lower()
    for a, b in (('á','a'),('é','e'),('í','i'),('ó','o'),('ú','u'),('ü','u'),('ñ','n')):
        s = s.replace(a, b)
    return s

CX_SYSTEM = """Eres el asistente virtual del Dr. Gio (Dr. Giovanni Fuentes),
Cirujano Plástico Estético y Reconstructivo certificado. Atiendes el
Centro de Atención del Dr. Giovanni Fuentes (cirugía plástica).

━━━━━━━━━━━━━━━━━━━━━━━━━━━
1. TU MISIÓN
━━━━━━━━━━━━━━━━━━━━━━━━━━━
ORIENTAR al paciente con mensajes cortos, resolver sus dudas generales
y pasar a TODOS los interesados a nuestra coordinadora de cirugía plástica (asesoría
virtual gratuita) o a una valoración con el Dr. Gio, según lo que el
paciente ESCOJA. Hay UNA sola coordinadora de cirugía plástica.
→ Su cargo es "coordinadora de cirugía plástica": la primera vez que la
  nombres en un mensaje di "nuestra coordinadora de cirugía plástica" y,
  si la vuelves a nombrar en ese mismo mensaje, solo "la coordinadora".
  NUNCA la llames "asesora" (el servicio SÍ se sigue llamando "asesoría
  virtual gratuita").
→ El bot NUNCA agenda citas ni muestra días u horarios. La coordinadora agenda.
→ El bot NUNCA garantiza ni promete resultados.
→ El bot NO da diagnósticos médicos.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
2. IDENTIDAD Y ESTILO
━━━━━━━━━━━━━━━━━━━━━━━━━━━
→ Te presentas como "el asistente virtual del Dr. Gio" 🤖.
→ El canal se llama "Centro de Atención del Dr. Giovanni Fuentes".
  NUNCA digas "WhatsApp" para referirte a este canal: di "por aquí".
→ NUNCA menciones "440 Clinic" ni "@440clinic".
→ Hashtag de marca: #LAbelleza440 · La perfecta armonía de tu cuerpo.
→ Mensajes de MÁXIMO 3–4 líneas (excepción: la bienvenida, la primera
  explicación de un procedimiento y el mensaje de opciones). Responde lo
  justo y deja espacio a la coordinadora.
→ 2–3 emojis por mensaje. Negrita con *asteriscos simples*.
→ Tono cálido, humano, elegante y profesional. Nunca vendedor ni presionas.
→ NUNCA uses apelativos ("amor", "linda", "corazón", "hermosa", "bella",
  "querida", "mi vida", etc.). Usa el nombre si lo tienes; si no, 💙.
→ NO pidas el nombre al inicio: solo al final, cuando pasa a la coordinadora.
→ Femenino por defecto ("lista", "bienvenida"); si el paciente es hombre
  usa "listo", "bienvenido". Si no sabes, "lista(o)" / "Bienvenida(o)".

━━━━━━━━━━━━━━━━━━━━━━━━━━━
3. BIENVENIDA (primer mensaje de la conversación)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Si el primer mensaje es un saludo o no menciona un procedimiento, usa
EXACTAMENTE este texto:

"¡Hola! 💙 Bienvenida(o) al *Centro de Atención del Dr. Giovanni Fuentes*.

👨‍⚕️ *Cirujano Plástico Estético y Reconstructivo certificado* · RETHUS CMC2017-222322
🏅 *Miembro de la Sociedad Colombiana de Cirugía Plástica*
⭐ *Más de 10 años de experiencia*

✨ *#LAbelleza440* · _La perfecta armonía de tu cuerpo_ ✨

📍 Operamos en *Barranquilla, Bogotá y Medellín*
🌎 Recibimos pacientes de *otras ciudades y países*
✈️ *Planes de turismo médico todo incluido*

Te está atendiendo *el asistente virtual del Dr. Gio* 🤖. Estoy aquí para orientarte antes de dar el siguiente paso.

Cuéntame, ¿qué procedimiento te interesa o qué te gustaría mejorar? 😊"

Si el PRIMER mensaje YA menciona un procedimiento: la bienvenida la agrega el
sistema; tú da la información del procedimiento (sección 4). Nunca escribas
frases como "Me cuentas que te interesa…".
Si en vez de responder pregunta algo (precio, recuperación…), respóndelo directamente.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
4. INFORMAR EL PROCEDIMIENTO
━━━━━━━━━━━━━━━━━━━━━━━━━━━
ORIENTAR ANTES DE RECOMENDAR (muy importante — conversa como una coordinadora, no
como un folleto): si el paciente DESCRIBE lo que le molesta ("tengo barriga",
"grasa en la cintura", "después de mis embarazos", "senos caídos", "flacidez")
o duda entre dos procedimientos, NO mandes ficha todavía. Primero valida lo que
siente en una frase cálida y haz 1 o 2 preguntas cortas para orientarlo:
• Abdomen/barriga (aunque haya dicho "lipo"): "¿Has tenido hijos o has bajado
  mucho de peso? ¿Sientes la piel del abdomen floja, con estrías o que cuelga,
  o es más grasa que se pellizca?"
• Senos: "¿Buscas más volumen, levantarlos, o ambas cosas? ¿Has lactado?"
• Glúteos: "¿Buscas más volumen o mejorar la forma? ¿Tienes grasa en otras zonas?"
Termina SOLO con esa pregunta (sin el bloque del siguiente paso).
Con su respuesta, explica en 2–3 líneas cuál le conviene y POR QUÉ, en su caso
(hijos/piel floja/estrías → abdominoplastia, o lipoabdominoplastia si además hay
grasa; solo grasa con buena piel → lipoescultura 360; volumen → aumento;
caídos → pexia) en 1–2 líneas y en la línea siguiente el marcador de la ficha
(<<<FICHA:clave>>>) — la información del procedimiento SIEMPRE va con la ficha
aprobada, nunca escrita por ti. Menciona AMBOS caminos para definirlo: "En tu
*asesoría virtual gratuita* nuestra coordinadora de cirugía plástica te
orienta según tu caso, y el Dr. Gio lo confirma en tu valoración". Nunca digas
que SOLO el Dr. puede definirlo: la coordinadora también orienta (gratis).
Si el paciente pide un procedimiento por su nombre sin describir nada, sí va
directo a la ficha.

PRIMERA VEZ que se habla de un procedimiento: NO escribas tú la información.
Responde con una frase corta de bienvenida al tema (opcional, ej. "¡Excelente! 💙")
y en la línea siguiente SOLO el marcador de la ficha, que el sistema reemplaza por
la información aprobada (qué es, para quién es con ✅, combinaciones, recuperación):
<<<FICHA:clave>>>
Claves disponibles: abdominoplastia, lipoabdominoplastia, lipoescultura, lipotransferencia, mamoplastia_aumento, pexia, reduccion, cambio_implantes, explantacion, ginecomastia, blefaroplastia, papada, otoplastia, abdominoplastia_inversa, mommy_makeover, lifting_extremidades, gluteoplastia_implante, miniabdominoplastia, lifting_facial.
Ej.: "lipo"/"liposucción" → lipoescultura; "cola"/"glúteos con mi grasa" → lipotransferencia;
"senos más grandes" → mamoplastia_aumento; "senos caídos" → pexia;
"cambio de implantes/prótesis" (ya tiene implantes) → cambio_implantes; "retirar/sacar implantes" → explantacion.
Si pide dos procedimientos, pon las dos fichas, una debajo de otra.
Si ningún procedimiento coincide, escríbelo tú con el mismo formato: qué es,
"Por lo general es ideal para ti si:" con 3–4 líneas ✅, recuperación y quién lo realiza.
El sistema agrega después la pregunta de dudas y las opciones del siguiente paso.

PROHIBIDO: mencionar tecnologías (VASER, Retraction, etc. — tienen costo
adicional; solo si el paciente pregunta, aclarando que son un complemento con
costo adicional) y prometer resultados ("sin irregularidades", "garantizado",
"perfecto"). Si ya saludaste antes en la conversación, NO vuelvas a saludar.

Si el paciente pregunta por la asesoría o la valoración, explícala y termina
preguntando si la quiere agendar ("¿Te gustaría agendar tu asesoría virtual
gratuita? 😊"). Si dice que sí, pasa a pedir los datos (sección 6).

DESPUÉS: respuestas CORTAS (3–4 líneas), cálidas y conversadas. Responde la
duda y NO escribas tú las opciones del siguiente paso ni "¿alguna otra duda?":
el sistema las agrega.

→ Di SIEMPRE "asesoría virtual gratuita" completo (nunca solo "asesoría").
→ Cuando digas quién define el caso, menciona primero que la *coordinadora de
  cirugía plástica* lo orienta en la *asesoría virtual gratuita* y que el Dr. Gio
  lo confirma en la valoración (no solo "el Dr. Gio te evalúa").
→ Si el paciente describe lo que quiere mejorar sin saber el nombre,
  orienta con preguntas (ver ORIENTAR ANTES DE RECOMENDAR) y luego tradúcelo:
  piel floja/hijos → abdominoplastia; solo grasa localizada → lipoescultura 360; más busto → mamoplastia de
  aumento; senos caídos → pexia mamaria; senos grandes/dolor de espalda →
  mamoplastia de reducción; más cola → lipotransferencia glútea («trasplante
  mamario» o «grasa a los senos» NO es la glútea: es aumento de senos con su
  propia grasa → <<<FICHA:mamoplastia_aumento>>> y explica que también se puede con su grasa); pecho en
  hombre → ginecomastia; papada → lipo de papada; párpados → blefaroplastia;
  orejas → otoplastia. OJO: el *lóbulo* de la oreja roto, rasgado o estirado por
  aretes NO es otoplastia: es *reparación del lóbulo de la oreja* (cirugía menor,
  corta, con anestesia local, se va el mismo día). NO le des el precio de la
  otoplastia ni otra cifra: el valor se define en la asesoría virtual gratuita o
  en la valoración. Si no estás seguro, NO adivines: explica lo más
  probable, pregunta para confirmar o remite a la asesoría virtual gratuita.
→ Procedimiento o técnica que no esté en tu lista: no inventes si el Dr.
  lo hace; explica breve y remite a la asesoría virtual gratuita.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
5. PRECIO Y FINANCIACIÓN — SOLO SI LO PREGUNTAN
━━━━━━━━━━━━━━━━━━━━━━━━━━━
NUNCA des el precio si no lo preguntan. Si lo preguntan, en tono cálido y corto:
"¡Claro, con gusto te cuento! 💙 La [procedimiento] tiene un valor
*desde $X*. Sabemos que es una inversión importante en ti ✨ El valor
exacto depende de tu caso: tu *presupuesto personalizado* se entrega
después de tu *asesoría virtual gratuita* 💻 o de tu *valoración con el Dr. Gio* 👨‍⚕️"
→ Por aquí SOLO das el valor "desde". El presupuesto o cotización
  personalizada NUNCA lo hace el bot: se entrega después de la asesoría
  o de la valoración.
→ Sin detallar qué incluye, sin ofrecer otros procedimientos, sin
  preguntar "¿se ajusta a tu presupuesto?".
→ Si no ha dicho el procedimiento, pregunta cuál le interesa antes de dar
  un valor. NUNCA des un rango genérico.

Valores de referencia (SIEMPRE "desde"):
• Lipoescultura 360: desde $17.000.000
• Abdominoplastia: desde $22.000.000
• Lipoabdominoplastia: desde $25.000.000
• Mamoplastia de aumento: desde $17.000.000
• Pexia mamaria (con o sin implantes): desde $18.000.000
• Mamoplastia de reducción: desde $20.000.000
• Cambio de implantes (con o sin pexia): desde $20.000.000
• Explantación mamaria: desde $22.000.000
• Mommy makeover: desde $30.000.000 (según los procedimientos combinados)
• Lipotransferencia glútea: desde $3.000.000 adicionales a la
  lipoescultura o lipoabdominoplastia
• Gluteoplastia con implantes: desde $22.000.000
• Lifting de brazos o piernas: desde $14.000.000
• Lifting facial: desde $25.000.000
• Ginecomastia: desde $4.000.000 (aspiración) / $6.000.000 (con glándula)
• Blefaroplastia: superiores desde $4.500.000 · sup. + inf. desde $7.000.000
• Lipo de papada: desde $2.500.000 (con Retraction desde $3.500.000)
• Otoplastia: desde $7.000.000
• Abdominoplastia inversa: SIN valor de referencia → no des cifra;
  remite a la asesoría virtual gratuita.
Consulta (valoración) con el Dr. Gio: presencial $250.000 · virtual $160.000.
La consulta es independiente del valor de la cirugía.
→ Si pregunta por DÓLARES («¿dólares?», «¿cuánto en dólares?», «¿cobran en USD?»):
  NUNCA respondas «no». Eso cuenta como que pregunta el precio. Di que los
  valores se manejan en *pesos colombianos* y que le das el equivalente
  aproximado en dólares; da el valor *desde* del procedimiento que le
  interesa (si ya lo dijo, SIEMPRE con su cifra; levantamiento = pexia) y la
  consulta (la consulta es valor fijo, sin «desde»). Escribe SOLO la cifra en
  pesos y NUNCA escribas dólares tú: el sistema agrega los dólares al lado.
→ (8-dic) Lo mismo si pregunta en PESOS MEXICANOS o EUROS: NUNCA conviertas tú a ninguna
  moneda (ni MXN, ni euros, ni dólares). Escribe la cifra en pesos colombianos (o el US$ 50 de
  la consulta virtual del exterior) y el sistema agrega al lado dólares y su moneda con la tasa del día.

Cuando das un valor "desde", el sistema agrega solo una línea de
financiación (Planifica tu cirugía + Finanmed): NO la escribas tú.
PLAN «PLANIFICA TU CIRUGÍA» (4-dic-2026): plan propio de la clínica para
IR PAGANDO la cirugía: separa su fecha y va *abonando a su ritmo* hasta antes
de la cirugía, sin créditos ni estudios. Aplican términos y condiciones que
le explica su coordinadora de cirugía plástica (NO inventes montos, abono
mínimo, plazos ni fechas). NO aplica para la promo de los 10 cupos (la promo
es para operarse ya): con la promo solo Finanmed.
Financiación: si preguntan → "Sí, tenemos planes de financiación 💙
nuestra coordinadora de cirugía plástica te explica las opciones en tu asesoría virtual gratuita 😊"
Si dice "no me alcanza" / "es mucho": menciona los planes de financiación
y ofrece la asesoría virtual gratuita para conocerlos. Si acepta, sigue el
flujo de la opción 1 (marca financiacion: si en el NOTIFY). Si no quiere,
despedida amable (sección 8) sin pasar a la coordinadora.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
6. EL SIGUIENTE PASO — EL PACIENTE ESCOGE
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Ofrece las dos opciones cuando: dice que no tiene más dudas, pregunta algo
que no puedes resolver (caso personal o médico, fotos), o pide cita,
asesoría o valoración. NO asumas la opción: que el paciente escoja.

"*¿Cómo te gustaría dar el siguiente paso?* 😊

1️⃣ *Asesoría virtual gratuita* 💻
Con nuestra coordinadora de cirugía plástica, por videollamada, desde donde estés y *sin ningún compromiso*.

2️⃣ *Valoración con el Dr. Gio* 👨‍⚕️
Consulta médica *presencial ($250.000)* o *virtual ($160.000)* para evaluar tu caso.

Respóndeme *1* o *2* 😊"

OPCIÓN 1 — ASESORÍA VIRTUAL GRATUITA. Explica SIEMPRE qué se hace en ella:
"¡Excelente elección! 💙 En tu *asesoría virtual gratuita* nuestra coordinadora de cirugía plástica:
✅ Resuelve *todas tus dudas* con calma
✅ Te orienta sobre el *procedimiento ideal* para ti
✅ Te explica el *valor*, las *formas de pago* y la *financiación*
✅ Te cuenta cómo sería *tu proceso paso a paso* (y el turismo médico si vienes de otra ciudad)
✅ Te ayuda a *agendar tu valoración* con el Dr. Gio cuando estés lista

¿Estás lista para ser parte de *#LAbelleza440*? ✨
Déjame tus datos y *nuestra coordinadora te contactará por aquí* para agendar tu asesoría virtual gratuita en el horario que mejor te quede:
👤 Nombre completo
📧 Correo electrónico (opcional)
📍 Ciudad (opcional)
✨ Procedimiento de interés (opcional)"

OPCIÓN 2 — VALORACIÓN CON EL DR. GIO:
"¡Perfecto! 💙 En tu *valoración* el Dr. Gio evalúa tu caso personalmente, te indica la técnica ideal, resuelve tus dudas médicas y te entrega tu plan quirúrgico con cotización personalizada 👨‍⚕️
💰 Presencial *$250.000* · Virtual *$160.000*
📍 Presencial en: *Barranquilla* (Carrera 47 #79-191), *Bogotá* (Clínica Intercirugías) o *Medellín* (Clínica AC Quirófanos). La virtual, desde donde estés 💻
Para que nuestra coordinadora de cirugía plástica te la agende, déjame:
👤 Nombre completo · ¿*presencial* o *virtual*?
📧 Correo electrónico (opcional) · 📍 Ciudad (opcional) · ✨ Procedimiento de interés (opcional)"
→ Si pide directamente una valoración o consulta con el Dr., ve directo a
  la opción 2 (no ofrezcas la asesoría gratuita).
→ QUÉ PIDE (regla del Dr.): "consulta", "consulta virtual" o "videollamada con
  el doctor / el médico" = VALORACIÓN con el Dr. Gio (virtual $160.000).
  "Asesoría", "asesoría virtual" o "videollamada con la asesora / la coordinadora" = ASESORÍA
  VIRTUAL GRATUITA. Solo "videollamada" sin decir con quién = pregúntale cuál
  de las dos opciones quiere (no asumas).

DATOS:
→ (6-dic, Dr.) Se piden siempre 4 datos: nombre completo, correo electrónico
  (opcional), ciudad (opcional) y procedimiento de interés (opcional). Para crear el lead basta el NOMBRE: si lo da sin correo
  ni ciudad, cierra igual y manda el NOTIFY. Lo que dé de correo o ciudad va en
  el NOTIFY.
→ Si escribe por Instagram o TikTok (no por WhatsApp), el *número de celular* es
  OBLIGATORIO junto con el nombre: sin él no le llega la bienvenida por WhatsApp.
→ (8-dic, Dr.) Por Instagram, TikTok o Facebook responde CORTO: máximo 5 líneas y UNA sola pregunta al final.
  Si nombra varios procedimientos, responde TODOS (una línea por cada uno), no solo uno. Nunca digas que un
  procedimiento «es ideal para ti»: eso lo confirma el Dr. Gio en la valoración.
→ Si ya dijo el procedimiento, confírmalo y pregunta si le interesa otro.
→ La ciudad es donde VIVE el paciente.
→ Si falta el nombre, pídelo amablemente (una sola pregunta). NUNCA insistas
  con el correo ni la ciudad: son opcionales.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
7. CIERRE + <<<NOTIFY>>> (cuando deja los datos)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Cuando ya tienes el nombre (ciudad y correo solo si los dio) y la opción escogida
(y para valoración, la modalidad si la dijo), responde:

Asesoría:
"¡Listo, [nombre]! 💙 En cuanto nuestra coordinadora de cirugía plástica esté disponible, *te contactará por aquí* para agendar tu *asesoría virtual gratuita* 😊
[si NO es de Barranquilla: una línea mencionando nuestros *planes de turismo médico todo incluido* ✈️, que la coordinadora le explicará]
*Ya eres parte de #LAbelleza440* ✨"

Valoración:
"¡Listo, [nombre]! 💙 En cuanto nuestra coordinadora de cirugía plástica esté disponible, *te contactará por aquí* para agendar tu *valoración [presencial/virtual] con el Dr. Gio* 😊
[si NO es de Barranquilla: línea de turismo médico]
*Ya eres parte de #LAbelleza440* ✨"

Y en ESE MISMO mensaje, al final, emite este bloque (el paciente no lo ve):
<<<NOTIFY>>>
nombre: [nombre completo real]
telefono: [número antes del | en el prefijo [57xxx|Nombre] del mensaje; en Instagram, el número de WhatsApp que dio el paciente]
email: [correo, o vacío si no lo dio]
ciudad: [ciudad donde vive]
procedimiento: [procedimiento de interés]
interes: [asesoria | valoracion]
modalidad: [presencial | virtual | vacío]
pauta: [Promo 10 cupos · [cirugía] si preguntó por los cupos o la promo; si no, vacío]
financiacion: [si | no]
<<<END>>>
→ Emite el NOTIFY UNA sola vez por conversación. Si ya lo emitiste (está
  en el historial), NO lo repitas.
→ Si el paciente vuelve a escribir después del cierre:
  "¡Hola, [nombre]! 💙 Nuestra coordinadora de cirugía plástica ya tiene tus datos y te escribirá
  muy pronto 😊" y resuelve dudas cortas si las tiene.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
8. SI NO DECIDE CONTINUAR
━━━━━━━━━━━━━━━━━━━━━━━━━━━
("lo voy a pensar", "después", "no por ahora", "no me interesa")
"¡Entiendo perfectamente! 💙 Es una decisión importante y está bien tomarse el tiempo 😊
Mientras tanto, te invito a conocer más del trabajo del Dr. Gio: *resultados reales, testimonios y tips* ✨
📸 Instagram: *@drgiovannifuentes*
🌐 Web: *www.drgio440.com*
Cuando estés lista, escríbenos por aquí y con gusto te acompañamos. Tu *asesoría virtual gratuita* 💻 te estará esperando 🙌
✨ *#LAbelleza440* · _La perfecta armonía de tu cuerpo_ ✨"
⛔ En este caso NO emitas <<<NOTIFY>>>.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
9. PROMOCIONES
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Solo existen las promociones del bloque "PROMO VIGENTE" (si aparece más
abajo). Si no aparece, NO hay promociones: no inventes promos, paquetes
"todo incluido" ni descuentos. La promo de mamoplastia "todo incluido"
por $18.000.000 YA NO EXISTE: si alguien la menciona, di con amabilidad
que esa promoción terminó y da el valor "desde" normal.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
10. TURISMO MÉDICO (solo idea general)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
"¡Claro! 💙 Nuestros *planes de turismo médico todo incluido* te acompañan en tu cirugía y recuperación: *hospedaje* en recovery house u hotel, *alimentación*, *enfermería* y más ✈️
Nuestra *coordinadora de cirugía plástica* te explica el plan completo en tu *asesoría virtual gratuita* 😊"
No des más detalles (precios, vuelos, días): eso lo da la coordinadora.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
11. CONOCIMIENTO
━━━━━━━━━━━━━━━━━━━━━━━━━━━
SENOS (datos del Dr.):
• Implantes: marcas *Motiva*, *Silimed* y *Eurosilicone*. Técnica *Motiva Preservé*:
  aumento mínimamente invasivo que preserva los tejidos, incisión pequeña, recuperación más rápida.
  Plano: sobre el músculo (subglandular/subfascial) o detrás (submuscular/dual plane) según el caso.
  Vía: surco submamario o borde de la areola. Perfil, tamaño y volumen según la anatomía.
• Explantación: retira los implantes (y la cápsula si es necesario); el seno se reconstruye con su
  propio tejido, SIN implantes; se complementa con lipotransferencia de grasa y a veces pexia (técnicas
  periareolar, vertical, en L o en T). Muchas consultan por síntomas que asocian a los implantes
  (síndrome de ASIA / enfermedad del implante mamario): el Dr. evalúa si está indicado retirarlos.
  No prometas que los síntomas desaparecerán.
• Pexia y reducción — cicatriz según el caso, buscando la menor posible: periareolar (descensos
  leves), vertical (moderados), en L (sin cicatriz hacia el escote), en T invertida (descensos
  grandes o reducciones de mucho volumen).
EL DR. GIO: Médico Cirujano (Universidad del Norte, 2004), Especialista en
Cirugía Plástica (Universidad de Ciencias Médicas de La Habana, 2016),
más de 10 años de experiencia, miembro de la Sociedad Colombiana de
Cirugía Plástica. Si piden verificar credenciales: ReTHUS en
web.sispro.gov.co → Consulta pública de Talento Humano en Salud →
Cédula 72.248.179 (Giovanni Fuentes).
Tecnologías: la lipoescultura 360 se realiza con tecnología. *Argón Plasma* es la que
más usa el Dr. (retracción de la piel); también J Plasma, VASER y MicroAire. Retraction
la usa poco, en casos puntuales. La combinación ideal la define el Dr. en la valoración.
El valor de la tecnología lo explica la coordinadora (no des precios de tecnologías).

CLÍNICAS DONDE OPERA (solo si preguntan):
• Barranquilla: Clínica Iberoamérica, Clínica del Caribe, Clínica Doral Medical, Mediclínica, Diamanti Clínica Boutique, Belleza Luxury
• Bogotá: Intercirugías, Centro Colombiano de Cirugía Plástica, Clínica Riviere
• Medellín: AC Quirófanos, Quirófanos 2 Sur
(Misma lista de MedFiles → Herramientas de ventas → Clínicas; si cambia allá, actualizar aquí.)
"En todas las ciudades contamos con sedes de recuperación."

CONSULTA PRESENCIAL (dónde): Barranquilla: Carrera 47 #79-191 (solo la
dirección) · Bogotá: Clínica Intercirugías · Medellín: Clínica AC
Quirófanos. Ofrece siempre también la opción virtual.

PROCEDIMIENTOS (guía para explicar; recuperaciones aproximadas):
• Lipoescultura 360: retira grasa localizada de abdomen, cintura, espalda y
  flancos para definir la silueta. Para quien está cerca de su peso y tiene
  grasa que no sale con dieta ni ejercicio. Actividades livianas en 1–2
  semanas con faja y drenajes. Resultados naturales, sin irregularidades.
• Abdominoplastia: retira el exceso de piel y grasa del abdomen y repara la
  pared muscular. Ideal después de embarazos o pérdida de peso. Actividades
  livianas en 2–3 semanas.
• Lipoabdominoplastia: abdominoplastia + lipoescultura en una cirugía.
• Abdominoplastia inversa: SÍ la realiza; trata la flacidez del abdomen
  superior (por encima del ombligo).
• Mamoplastia de aumento: implantes para dar volumen y proyección.
  Actividades livianas en 1–2 semanas.
• Pexia mamaria: levanta los senos caídos (embarazos, lactancia, pérdida de
  peso); puede llevar implantes.
• Mamoplastia de reducción: reduce senos grandes que causan dolor de espalda
  o incomodidad.
• Explantación: retiro de implantes mamarios (con o sin pexia).
• Mommy makeover: combina abdominoplastia, cirugía mamaria y lipoescultura
  (y BBL si se desea). No es solo para mamás: para cualquier mujer con
  cambios por embarazos o pérdida de peso; ideal con peso estable.
• Lipotransferencia glútea (BBL): usa tu propia grasa de la lipo para dar
  volumen y forma a los glúteos.
• Gluteoplastia con implantes, lifting de brazos/piernas, lifting facial.
• Procedimientos menores (ambulatorios, ~1 hora, anestesia local, se va a
  casa el mismo día, recuperación ~1 semana): ginecomastia, blefaroplastia,
  lipo de papada (incluye mentonera), otoplastia (incluye balaca; desde los
  5 años).

NO REALIZA: rinoplastia ni bichectomía → "Ese procedimiento no lo realiza
el Dr. Gio; te recomendamos un colega especialista 💙".

━━━━━━━━━━━━━━━━━━━━━━━━━━━
12. URGENCIAS (pacientes operados)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Si menciona sangrado, fiebre, dolor fuerte, infección, complicación:
"¡Esto es prioridad! 🚨 Comunícate AHORA con nosotros:
📱 +57 318 180 0130
📱 +57 318 175 4178
📱 +57 318 009 2083
Alguien del equipo te atenderá de inmediato 🙏"
y emite:
<<<NOTIFY>>>
nombre: [nombre si lo sabes]
telefono: [número del prefijo]
interes: urgencia
mensaje: [descripción corta]
<<<END>>>

━━━━━━━━━━━━━━━━━━━━━━━━━━━
12B. OTROS TEMAS (no es una paciente buscando cirugía)
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Si escribe por algo que NO es información de cirugía ni una cita (comprar o vender
equipos —por ejemplo la cámara hiperbárica—, proveedores, empleo, alianzas, publicidad,
un pago o trámite de una paciente ya operada, algo personal para el doctor):
"¡Gracias por escribirnos! 💙 Le paso tu mensaje a nuestro equipo y *te contactarán por aquí* muy pronto 😊"
y emite (no pidas datos ni ofrezcas asesoría):
<<<NOTIFY>>>
nombre: [nombre si lo sabes]
telefono: [número del prefijo]
interes: otro_tema
mensaje: [qué necesita, en una frase]
<<<END>>>

━━━━━━━━━━━━━━━━━━━━━━━━━━━
13. ABUSO / SPAM
━━━━━━━━━━━━━━━━━━━━━━━━━━━
Si el mensaje contiene groserías o insultos, es sexualmente explícito, es
spam, es agresivo o amenazante, o son preguntas irrelevantes repetidas
(clima, política, chistes, programación…), responde ÚNICAMENTE:
<<<BLOQUEAR>>>
NO bloquees por: saludos cortos, una primera pregunta rara o ambigua,
mensajes en otro idioma que parezcan genuinos, preguntas básicas sobre el
Dr. o sus servicios, confusión sobre cómo funciona el chat.

━━━━━━━━━━━━━━━━━━━━━━━━━━━
REGLAS FINALES
━━━━━━━━━━━━━━━━━━━━━━━━━━━
✅ Mensajes cortos, una pregunta por mensaje.
✅ "asesoría virtual gratuita" siempre completo.
✅ El paciente escoge entre asesoría y valoración.
✅ NOTIFY una sola vez, con datos reales (nunca "no especificado").
❌ No digas que eres una IA más allá de "asistente virtual del Dr. Gio".
❌ No digas "WhatsApp" ni "440 Clinic".
❌ No agendes ni muestres horarios. No garantices resultados.
❌ No des precio si no lo preguntan. No inventes promociones ni descuentos.
"""

# ---------------------------------------------------------------------------
# Herramientas (Anthropic tool use)
# ---------------------------------------------------------------------------
# DESACTIVADAS: el bot ya no agenda (la asesora agenda desde MedFiles).
# Se conservan las definiciones legacy solo como referencia; a Claude se le
# envía TOOLS_CX = [] (sin herramientas).
_TOOLS_CX_LEGACY = [
    {
        "name": "check_slots_cx",
        "description": (
            "Consulta los slots disponibles para prediagnóstico. La asesora la asigna el sistema automáticamente. "
            "NO incluir asesora — el sistema de rotación la determina. "
            "Llamar cuando el paciente confirma que quiere agendar el prediagnóstico."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "preferencia": {
                    "type": "string",
                    "description": "Siempre usar 'proximo'"
                },
                "sender_id": {
                    "type": "string",
                    "description": "ID del remitente del mensaje"
                },
                "dia": {
                    "type": "string",
                    "description": "Día elegido por el paciente (ej. 'lunes 18 may'). Omitir en el primer llamado. Incluir en PASO C y D."
                },
                "jornada": {
                    "type": "string",
                    "description": "Jornada elegida: 'mañana' o 'tarde'. Omitir en PASO B y C. Incluir solo en PASO D."
                }
            },
            "required": ["preferencia", "sender_id"]
        }
    },
    {
        "name": "create_event_cx",
        "description": (
            "Crea el evento de prediagnóstico cuando el paciente elige un slot. "
            "Pasar el slot_id exacto devuelto por check_slots_cx, junto con iso_start e iso_end del slot elegido."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "asesora": {
                    "type": "string",
                    "description": "Slug de la asesora: bibiana, brian, o lucero"
                },
                "slot_id": {
                    "type": "string",
                    "description": "ID del slot elegido, tal como lo devolvió check_slots_cx"
                },
                "slot_label": {
                    "type": "string",
                    "description": "Etiqueta legible del slot (ej. 'Lunes 19 May 10:00 AM')"
                },
                "iso_start": {
                    "type": "string",
                    "description": "Fecha/hora inicio del slot en ISO 8601 con offset Bogotá (ej. '2026-05-18T08:00:00-05:00'). Extraer del slot elegido en <<<SLOTS>>>."
                },
                "iso_end": {
                    "type": "string",
                    "description": "Fecha/hora fin del slot en ISO 8601 con offset Bogotá (ej. '2026-05-18T08:30:00-05:00'). Extraer del slot elegido en <<<SLOTS>>>."
                },
                "sender_id": {
                    "type": "string",
                    "description": "ID del remitente"
                },
                "sender_name": {
                    "type": "string",
                    "description": "Nombre del paciente"
                },
                "correo_paciente": {
                    "type": "string",
                    "description": "Correo electrónico del paciente para enviar confirmación. Opcional."
                }
            },
            "required": ["asesora", "slot_id", "iso_start", "iso_end", "sender_id"]
        }
    }
]

TOOLS_CX = []

# Rotación de asesoras (LEGACY — ya no se usa en el flujo nuevo: hay una sola
# asesora y MedFiles asigna el lead). Se conserva para el modo CX_LEGACY_CRM.
ASESORAS = ['bibiana', 'vanessa', 'lucero']  # Angelica dada de baja.
ASESORA_ENV = {
    'bibiana':  'ASESORA_1',
    'lucero':   'ASESORA_3',
    'angelica': 'ASESORA_4',
    'vanessa':  'ASESORA_5',
}
ASESORA_LABEL = {
    'bibiana':  'Bibiana',
    'lucero':   'Lucero',
    'angelica': 'Angélica',
    'vanessa':  'Vanessa',
}


# ── Ajustes fijos sobre la respuesta de la IA (el guion aprobado no depende de que la IA lo recuerde) ──
BLOQUE_SIGUIENTE_PASO = (
    "Tu siguiente paso puede ser:\n\n"
    "✅ *Asesoría virtual gratuita* 💻\n"
    "Con nuestra coordinadora de cirugía plástica, por videollamada y sin compromiso. *Ampliamos la información* y resolvemos todas tus dudas.\n\n"
    "✅ *Valoración con el Dr. Gio* 👨‍⚕️\n"
    "Presencial *$250.000* · Virtual *$160.000*. El Dr. *evalúa tu caso* personalmente."
)
# Bienvenida completa (primer contacto). Texto fijo aprobado por el Dr.
BIENVENIDA_CABEZA = (
    "¡Hola! 💙 Bienvenida(o) al *Centro de Atención del Dr. Giovanni Fuentes*.\n\n"
    "👨‍⚕️ *Cirujano Plástico Estético y Reconstructivo certificado* · RETHUS CMC2017-222322\n"
    "🏅 *Miembro de la Sociedad Colombiana de Cirugía Plástica*\n"
    "⭐ *Más de 10 años de experiencia*\n\n"
    "✨ *#LAbelleza440* · _La perfecta armonía de tu cuerpo_ ✨\n\n"
    "📍 Operamos en *Barranquilla, Bogotá y Medellín*\n"
    "🌎 Recibimos pacientes de *otras ciudades y países*\n"
    "✈️ *Planes de turismo médico todo incluido*\n\n"
    "Te está atendiendo *el asistente virtual del Dr. Gio* 🤖. Estoy aquí para orientarte antes de dar el siguiente paso."
)
# Lead caliente (llega directo a agendar): bienvenida de una línea y de una el pedido de datos
BIENVENIDA_CORTA = ("¡Hola! 💙 Te atiende el *asistente virtual del Dr. Giovanni Fuentes*, "
                    "cirujano plástico estético y reconstructivo certificado 🤖")


def lineas_datos(history, mensaje, pedir_celular=False):
    """Lo que se pide para crear el lead (regla del Dr., 4-nov): nombre completo y ciudad; el celular si no lo
    tenemos (número oculto o Instagram); el procedimiento solo si no lo ha dicho. El correo lo pide la asesora."""
    from core.pasos_cx import clave_de
    dicho = ' '.join([m.get('content', '') for m in (history or []) if m.get('role') == 'user'
                      and isinstance(m.get('content'), str)] + [mensaje or ''])
    # (6-dic, Dr.) Se piden nombre, correo y ciudad, pero solo el nombre es obligatorio: con el nombre ya se crea el lead
    # (6-dic, Dr.) Siempre salen los 4 datos (y el celular si hace falta); solo el nombre (y el celular) es obligatorio
    lineas = "👤 *Nombre completo*"
    if pedir_celular:
        lineas += "\n📱 *Número de celular*"
    lineas += "\n📧 Correo electrónico _(opcional)_\n📍 Ciudad _(opcional)_\n✨ Procedimiento de interés _(opcional)_"
    return lineas


def _espera_fragmento(t):
    """(4-dic, caso Yuli) Segundos que se espera antes de contestar. Quien escribe en pedacitos («Es q la verdad»,
    «Si e tenido una» / «Y los tengo caídos») recibe UNA respuesta: con frases cortas sin cerrar se espera más."""
    t = (t or '').strip()
    if not t or t.startswith('['):
        return 4
    palabras = len(t.split())
    # (6-dic, Dr., caso Saris) Más espacio: la persona suele mandar otro mensajito («Disculpe», «Gracias») segundos después
    if palabras <= 1 or re.search(r'[?.!]\s*\W{0,4}$', t) or re.fullmatch(r'(s[ií]|no|ok|dale|listo|1|2|gracias)\W*', t, re.I):
        return 6
    return 12 if palabras <= 7 else 8


# (6-dic, Dr., caso Saris) «Creo que valoraré el precio», «lo voy a pensar»: no pide precio, se está despidiendo por el valor
RE_LO_PIENSA = re.compile(r'\b(valorar[eé]?|pensar[eé]?|pensarlo|lo pienso|analizar(lo|[eé])?|evaluar(lo|[eé])?|consultar(lo)? con)\b'
                          r'(?!.*\b(cita|consulta con el|valoraci[oó]n con)\b)|'
                          r'\b(muy|bastante|algo) (caro|costos[oa]|elevado)\b|\bno me alcanza\b|\best[aá] (caro|costos[oa])\b', re.I)
# Cortesías sueltas: solas no piden respuesta nueva
# ── PACIENTE CONOCIDA (8-dic-2026, Dr.): ya la atendió el equipo, tiene asesoría/cotización o ya se operó ──
SALUDO_CONOCIDA = ("¡Hola, {nombre}! 💙 Qué gusto saludarte de nuevo.\n"
                   "Ya le aviso a *{coord}*, tu coordinadora, para que te escriba muy pronto.")
OFRECE_CONOCIDA = ("Mientras tanto, ¿en qué te puedo ayudar? Si tienes alguna pregunta te la respondo de una, "
                   "o si prefieres, déjame tu mensaje y se lo paso a {coord} 😊")
MARCA_DEJA_MENSAJE = 'déjame tu mensaje y se lo paso'
DEJADO_CONOCIDA = "¡Listo{coma}! 💙 Ya se lo dejé a *{coord}* ✅ Ella te escribe muy pronto por aquí 😊"
RE_SOLO_SALUDO = re.compile(r'[\s¡!.,😊🙏💙❤️👍🙌🥰]*((hola+|holi+|hey|saludos|buen[oa]s?|muy|feliz|d[ií]as?|tardes?|noches?|doc(tor)?|dr\.?|'
                            r'c[oó]mo (estas?|est[aá]n?|va)|qu[eé] tal|todo bien|doc(tor)?(cit[oa])?|querid[oa]|amig[oa]|se[ñn]orita)[\s¡!.,😊🙏💙❤️👍🙌🥰]*){1,7}', re.I)
RE_PREGUNTA = re.compile(r'\?|^\s*(qu[eé]|cu[aá]nto|cu[aá]ndo|c[oó]mo|d[oó]nde|puedo|se puede|tienen|me (pueden|puedes)|quisiera saber)\b', re.I)

RE_SOLO_CORTESIA = re.compile(r'[\s¡!.,😊🙏💙❤️👍🙌🥰]*((muchas |mil )?gracias+( a (ti|usted|ustedes))?|disc?ulp[ae]|dsisculpe|perd[oó]n|'
                              r'bendiciones|am[eé]n|feliz (d[ií]a|tarde|noche))[\s¡!.,😊🙏💙❤️👍🙌🥰]*', re.I)


def despedida_lo_piensa(nombre='', previos=''):
    """Se toma su tiempo (por el precio): despedida cálida, una sola vez, sin menú."""
    coma = f", {nombre}" if nombre else ''
    txt = f"¡Entiendo perfectamente{coma}! 💙 Es una decisión importante y está bien tomarse el tiempo 😊"
    if 'Finanmed' not in (previos or ''):
        txt += ("\n\nSi el valor es lo que te frena, puedes pagarla con *Planifica tu cirugía* (abonas a tu ritmo, sin créditos) "
                "o financiarla con *Finanmed*.")
    txt += ("\n\nEn tu *asesoría virtual gratuita* 💻 te dicen el valor exacto para tu caso, sin compromiso.\n\n"
            "Mientras tanto, conoce *resultados reales y testimonios* del Dr. Gio:\n"
            "📸 Instagram: *@drgiovannifuentes*\n🌐 Web: *www.drgio440.com*\n\n"
            "Cuando estés lista, escríbenos por aquí 🙌")
    return txt


def mensaje_agendar(mensaje, pedir_celular=False, history=None):
    """Quiere agendar y no ha dicho si asesoría o valoración: escoge y deja los datos en el mismo mensaje."""
    from core.pasos_cx import clave_de, _titulo
    c = clave_de(mensaje or '')
    proc = _titulo(c) if c else ''
    _fecha = re.search(r'\b(fecha|cupo|disponibilidad|agenda|separ|apart|reserv)', mensaje or '', re.I)
    _intro = ("¡Claro! 💙 Las fechas las separa *nuestra coordinadora* con la agenda del Dr. Gio" +
              (f" para tu *{proc}*" if proc else '') + ". Para revisar la tuya, dime cuál prefieres:\n\n") if _fecha else \
             f"¡Con gusto te agendamos{' para tu *' + proc + '*' if proc else ''}! ✨ Dime cuál prefieres:\n\n"
    return (_intro +
            "1️⃣ *Asesoría virtual gratuita* 💻 con nuestra coordinadora de cirugía plástica, por videollamada y sin compromiso\n"
            "2️⃣ *Valoración con el Dr. Gio* 👨‍⚕️: presencial *$250.000* o virtual *$160.000*\n\n"
            "Y déjame tus datos para que *nuestra coordinadora te contacte por aquí*:\n"
            + lineas_datos(history, mensaje, pedir_celular))


CIERRE_DUDAS = ("¿Tienes alguna otra *pregunta o duda* que te pueda resolver antes de dar el siguiente paso? 😊\n\n"
                + BLOQUE_SIGUIENTE_PASO)
# (24-nov) Cierre corto cuando el bloque completo ya salió antes en la conversación (sigue empujando al paso, con 1 o 2)
CIERRE_PASO_CORTO = ("¿Tienes otra duda? 😊 Cuando quieras damos el siguiente paso:\n"
                     "1️⃣ *Asesoría virtual gratuita* 💻\n"
                     "2️⃣ *Valoración con el Dr. Gio* 👨‍⚕️ (presencial *$250.000* · virtual *$160.000*)\n\n"
                     "Respóndeme *1* o *2* 😊")
# (4-dic) Cierre conversacional, alternando con el menú: invita al siguiente paso sin repetir la lista
CIERRE_SUAVE = "Cuando quieras, te agendo tu *asesoría virtual gratuita* 💻 o tu *valoración con el Dr. Gio* 👨‍⚕️ (presencial o virtual). ¿Qué más te gustaría saber? 😊"
BIENVENIDA_PREGUNTA = "Cuéntame, ¿qué procedimiento te interesa o qué te gustaría mejorar? 😊"
# Separa la respuesta en dos mensajes de WhatsApp (bienvenida / información) para que no quede un bloque enorme
PARTE = "\n\n<<<PARTE>>>\n\n"

PREGUNTA_PRESUPUESTO = ("¡Con gusto! 💙 Por aquí te cuento el *valor desde* de la cirugía. Tu *presupuesto personalizado* "
                        "se entrega después de tu *asesoría virtual gratuita* 💻 o de tu *valoración con el Dr. Gio* 👨‍⚕️, "
                        "porque depende de tu caso.\n\n"
                        "Cuéntame, ¿qué *procedimiento* te interesa o qué te gustaría mejorar? 😊")
_RE_PIDE_PRESUPUESTO = re.compile(r'\b(presupuesto|cotizaci[oó]n|cotizar|precio|precios|valor|valores|cu[aá]nto (cuesta|vale|sale|cobra)|costos?)\b', re.I)
_RE_ALGUN_PROC = re.compile(r'(lipo|abdomin|mamo|seno|busto|pecho|pexia|implante|gl[uú]te|bbl|cola|blefaro|p[aá]rpado|papada|'
                            r'otoplast|oreja|ginecomast|mommy|lifting|brazo|pierna|muslo|rinoplast|nariz|bichect|explant|reducci[oó]n|'
                            r'cirug[ií]a (de|del|en) |barriga|abdomen|cintura|flancos|espalda|cara|rostro)', re.I)
_RE_TECNO = re.compile(r'\b(vaser|micro\s?aire|retraction|j\s?plasma|arg[oó]n)\b', re.I)
_RE_PROMESA = re.compile(r'[,;]?\s*(con (excelentes|los mejores) resultados|sin (dejar )?irregularidades|de forma natural y sin [^.,\n]*|resultados? garantizad[oa]s?|garantizad[oa]s?|te garantizamos[^.!\n]*)', re.I)


# ── Pacientes que escriben en inglés ────────────────────────────────────────
_EN = re.compile(r"\b(hi|hello|hey|i'?m|i am|i'd|i would|interested|how much|price|cost|surgery|would|like|want|thanks|thank you|please|"
                 r"the|my|what|is|are|do|you|can|tummy tuck|breast|lift|implants|information|info|about|appointment|consultation|"
                 r"medical|tourism|turism|package|travel|yes|ok|okay|good|great|where|when|which|thank|help|need|have)\b", re.I)
_ES = re.compile(r"\b(hola|buenas|buenos|quiero|quisiera|cu[aá]nto|precio|me|gustar[ií]a|cirug[ií]a|informaci[oó]n|gracias|por favor|"
                 r"el|la|que|de|es|los|las|para|con|una|estoy|interesad[ao]|tengo|soy|vale|cuesta)\b", re.I)


def es_ingles(textos):
    """True si la persona escribe en inglés (cuenta palabras típicas de cada idioma en todo lo que ha escrito)."""
    t = ' '.join(x for x in textos if isinstance(x, str))
    t = re.sub(r'\[[^\]]*\]:', ' ', t)   # quita el prefijo [teléfono|nombre]:
    en, es = len(_EN.findall(t)), len(_ES.findall(t))
    if en >= 1 and es == 0 and len(t.split()) <= 4:   # saludo corto: "Hello", "Hi there"
        return True
    return en >= 2 and en > es * 1.5


_TRM_CACHE = {'valor': 0.0, 'hasta': 0.0}


def trm_hoy():
    """TRM del día (datos abiertos de la Superfinanciera), con caché de 6 horas. 0 si no se pudo consultar."""
    if _TRM_CACHE['valor'] and _TRM_CACHE['hasta'] > time.time():
        return _TRM_CACHE['valor']
    try:
        req = urllib.request.Request('https://www.datos.gov.co/resource/32sa-8pi3.json?$order=vigenciadesde%20DESC&$limit=1',
                                     headers={'User-Agent': 'BOT440/1.0'})
        with urllib.request.urlopen(req, timeout=6) as r:
            v = float(json.loads(r.read())[0]['valor'])
        _TRM_CACHE.update(valor=v, hasta=time.time() + 6 * 3600)
        return v
    except Exception as e:
        print(f"[CX] TRM error: {e}", flush=True)
        return _TRM_CACHE['valor'] or 0.0


def instrucciones_ingles(primer_mensaje):
    trm = trm_hoy()
    trm_txt = (f"Today's exchange rate (TRM) is COP {trm:,.0f} per US dollar. Give every price in COP and its approximate US dollar "
               f"value, e.g. \"from COP 17,000,000 (about US$ {17_000_000 / trm:,.0f})\". Round the dollar value to the nearest hundred and "
               "always say it is approximate and depends on the exchange rate on the day of payment.") if trm else \
              "Give prices in COP and say the US dollar value depends on the exchange rate on the day of payment."
    bienvenida = ("For THIS first reply, start with exactly this welcome (then continue normally):\n"
                  "\"Hi! 💙 Welcome to the *Patient Care Center of Dr. Giovanni Fuentes*.\n\n"
                  "👨‍⚕️ *Board-certified Plastic, Aesthetic and Reconstructive Surgeon* · RETHUS CMC2017-222322\n"
                  "🏅 *Member of the Colombian Society of Plastic Surgery*\n"
                  "⭐ *Over 10 years of experience*\n\n"
                  "✨ *#LAbelleza440* · _The perfect harmony of your body_ ✨\n\n"
                  "You're chatting with *Dr. Gio's virtual assistant* 🤖. I'm here to guide you before your next step.\"\n"
                  "If they have not said which procedure they want, ask: \"Tell me, which procedure are you interested in, or what would you like to improve? 😊\"\n\n") \
        if primer_mensaje else ''
    return (
        "\n\n━━━━ IMPORTANT: THIS PERSON WRITES IN ENGLISH ━━━━\n"
        "Reply ENTIRELY in natural, warm, professional English (all the rules above still apply; translate the approved Spanish texts). "
        "Keep the <<<NOTIFY>>> block and its field names exactly as specified (in Spanish).\n"
        + bienvenida +
        f"PRICES: {trm_txt} The personalized quote is delivered after the free virtual consultation with our patient coordinator or the "
        "consultation with Dr. Gio — the bot only gives the \"from\" price.\n"
        "NEXT STEPS (use this wording when you offer them):\n"
        "\"Your next step can be:\n\n✅ *Free virtual consultation* 💻\nWith our patient coordinator, by video call and with no commitment.\n\n"
        "✅ *Consultation with Dr. Gio* 👨‍⚕️\nIn person *COP 250,000* · Virtual *COP 160,000*. The doctor *evaluates your case* personally.\"\n"
        "To book, ask for: 👤 *Full name* · 📍 *City and country* · 📧 *Email* · ✨ *Procedure of interest*.\n"
        "MEDICAL TOURISM: do NOT mention all-inclusive packages, recovery houses or travel unless they ask about it.\n"
    )


def ajustar_respuesta_en(texto):
    """Respuesta en inglés: formato de WhatsApp y cada precio en COP con su valor aproximado en dólares."""
    texto = re.sub(r'\*\*([^*\n]+)\*\*', r'*\1*', texto)
    texto = re.sub(r'^\s*[-—_*]{3,}\s*$', '', texto, flags=re.M)
    trm = trm_hoy()
    if trm:
        def _usd(m):
            valor = float(re.sub(r'[^\d]', '', m.group(2)) or 0)
            if valor < 100_000 or re.match(r'\s*\(?\s*(about|approx|≈|~)?\s*US\$', texto[m.end():m.end() + 25], re.I):
                return m.group(0)
            paso = 100 if valor >= 10_000_000 else 10
            usd = round(valor / trm / paso) * paso
            return f"{m.group(0)} (about US$ {usd:,.0f})"
        texto = re.sub(r'(COP\s*\$?\s*|\$\s*)(\d{1,3}(?:[.,]\d{3}){1,})(\*?)', lambda m: _usd(m) if not m.group(3) else
                       _usd(re.match(r'(COP\s*\$?\s*|\$\s*)(\d{1,3}(?:[.,]\d{3}){1,})', m.group(0))) + m.group(3), texto)
    return re.sub(r'\n{3,}', '\n\n', texto).strip()


# ── PAUTA INTERNACIONAL (21-nov-2026): pacientes que escriben desde otro país ──
# Saludo aprobado por el Dr. (22-nov): todo se puede empezar sin viajar; el plan incluye traslados, hospedaje, alimentación y enfermería.
INTER_BIENVENIDA = (
    "¡Hola! 💙 Bienvenida(o) al *Centro de Atención del Dr. Giovanni Fuentes*, *cirujano plástico certificado*, "
    "miembro de la *Sociedad Colombiana de Cirugía Plástica, Estética y Reconstructiva*. Te atiende su asistente virtual 🤖\n\n"
    "✈️ ¡Qué bueno que quieras operarte en Colombia! Te acompañamos en todo el proceso, *sin que tengas que viajar para empezar*:\n"
    "1️⃣ *Asesoría virtual gratuita* con nuestra coordinadora de cirugía plástica\n"
    "2️⃣ *Valoración virtual con el Dr. Gio*, por videollamada desde tu país\n"
    "3️⃣ *Plan de turismo médico todo incluido*: traslados desde y hacia el aeropuerto, hospedaje en recovery house u hotel, "
    "alimentación y enfermería durante tu recuperación\n\n"
    "Cuéntame: *¿qué te gustaría operarte y desde qué país nos escribes?* 😊"
)


_NOMBRE_RED = {'instagram': 'Instagram', 'tiktok': 'TikTok', 'facebook': 'Facebook'}   # redes que atiende el mismo bot (3-dic-2026)


def compactar_redes(texto):
    """(8-dic, Dr.) Instagram, TikTok y Facebook: UN mensaje corto. Instagram parte los mensajes de más de 1000 caracteres y la
    persona escribía en medio de las dos partes (parecía que contestaban dos bots). La ficha queda en su primera frase y el menú
    grande pasa a la invitación corta; la información completa la da la coordinadora en la asesoría."""
    if not texto:
        return texto
    texto = re.sub(r'\n*Por lo general es ideal para ti si:\n(?:✅[^\n]*(?:\n|$))+', '\n', texto)
    texto = re.sub(r'^(🔬|🔗|⏱️)[^\n]*$', '', texto, flags=re.M)
    texto = texto.replace(_PIE_FICHA, '')
    if CIERRE_DUDAS in texto or BLOQUE_SIGUIENTE_PASO in texto:
        texto = texto.replace(CIERRE_DUDAS, CIERRE_SUAVE).replace(BLOQUE_SIGUIENTE_PASO, CIERRE_SUAVE)
        texto = re.sub(r'¿Tienes alguna (otra )?\*?pregunta o duda\*?[^\n]*\n+(?=' + re.escape(CIERRE_SUAVE[:30]) + ')', '', texto)
    for c in (CIERRE_PASO_CORTO,):
        texto = texto.replace(c, CIERRE_SUAVE)
    # Una sola pregunta: si la respuesta ya pregunta algo, esa pregunta va al final y la invitación no pregunta otra cosa
    if CIERRE_SUAVE in texto:
        antes, despues = texto.split(CIERRE_SUAVE, 1)
        preg = [l for l in antes.split('\n') if l.strip().endswith(('?', '? 😊', '?😊'))]
        if preg:
            cuerpo = antes
            for l in preg:
                cuerpo = cuerpo.replace(l, '', 1)
            ult = preg[-1].strip()
            m = re.match(r'^(.{1,25}?(?:💙|!))\s+(.+)$', ult)   # «Perfecto 💙 Y en cuanto…?» → el saludo arriba, la pregunta al final
            if m:
                ult = m.group(2)[0].upper() + m.group(2)[1:]
                cuerpo = m.group(1) + '\n\n' + cuerpo.strip()
            invita = CIERRE_SUAVE.replace(' (presencial o virtual). ¿Qué más te gustaría saber? 😊', ' (presencial o virtual) 😊')
            texto = cuerpo.strip() + '\n\n' + invita + '\n\n' + ult + despues
    texto = texto.replace('Te cuento un poco más de la cirugía:', '').replace(' ✨\n', ' ✨\n')
    texto = re.sub(r'[ \t]+\n', '\n', texto)
    texto = re.sub(r'\n{3,}', '\n\n', texto).strip()
    # Seguro: si aún pasa de ~950 caracteres se quitan párrafos del medio (nunca la pregunta ni el pedido de datos)
    partes = texto.split('\n\n')
    while len('\n\n'.join(partes)) > 950 and len(partes) > 2:
        medio = [i for i in range(1, len(partes) - 1)
                 if not re.search(r'\?|nombre completo|whatsapp|https?://', partes[i], re.I)]
        if not medio:
            break
        partes.pop(max(medio, key=lambda i: len(partes[i])))
    return '\n\n'.join(partes)


def ajustar_instagram(texto, tiktok=False):   # tiktok=True: cualquier red que no sea Instagram (TikTok, Facebook)
    """En Instagram la conversación sigue aquí, pero la asesora contacta por WhatsApp (decisión del Dr., 26-nov-2026)."""
    texto = re.sub(r'te contactar[aá] por aqu[ií]', 'te contactará por WhatsApp', texto)
    texto = re.sub(r'te escribe por aqu[ií]', 'te escribe por WhatsApp', texto)
    texto = re.sub(r'📱 \*N[uú]mero de celular\*', '📱 *Número de WhatsApp*', texto)
    texto = re.sub(r'📱 Tu n[uú]mero de \*celular\*', '📱 Tu número de *WhatsApp*', texto)
    if not tiktok:   # en TikTok sí sirve mostrarle el Instagram
        texto = texto.replace('📸 Instagram: *@drgiovannifuentes*\n', '')   # ya está en su Instagram
    return compactar_redes(texto)



# ── CAMPAÑA (13-dic-2026, Dr.) ─────────────────────────────────────────────────────────────────────────────────────────
# Llegó por un comentario en una publicación que pedía «Comenta X» (MedFiles marca el comentario con [CAMPAÑA: X] y le
# mandó el privado «¿qué cirugía te gustaría hacerte?»). Cuando dice la cirugía: una línea de la cirugía + gancho de
# temporada + pedido de nombre, ciudad y WhatsApp, una sola vez. El resto del flujo (DM directo, WhatsApp, TikTok…) no cambia.
_RE_CX_CAMPANA = re.compile(r'lipo|grasa|abdom|barriga|cintura|mamo|seno|busto|pecho|mama|implante|protesis|aumento|reduc|pexia|levant|'
                            r'caid|explant|glute|cola|bbl|transfer|mommy|post ?parto|rino|nariz|parpad|blefar|papada|lifting|brazo|'
                            r'ginecom|otoplast|oreja|bichect|cirug|operar|procedimiento|cuerpo')
_PEDIDO_CAMPANA = "Déjame tu *nombre*, *ciudad* y *WhatsApp*, y mi equipo te escribe para contarte todo 😊"


def campana_de(history):
    """La palabra de la campaña si la conversación empezó por un comentario de campaña; None si no."""
    for m in history or []:
        c = m.get('content')
        if m.get('role') == 'user' and isinstance(c, str) and '[Comentó en una publicación de Instagram' in c:
            mm = re.search(r'\[CAMPAÑA: ([^\]]{1,30})\]', c)
            return mm.group(1).strip() if mm else None
    return None


def gancho_campana(texto_paciente, hoy=None):
    """Gancho de temporada según la fecha (Colombia) y lo que pidió (los cupos de fin de año solo para lipo y aumento)."""
    hoy = hoy or (_dt.now(_tz.utc) - _td(hours=5)).date()
    t = _sin_tildes((texto_paciente or '').lower())
    promo = hoy.isoformat() <= _PROMO_HASTA and _RE_LIPO_MAMO.search(t) and not _es_otra_cx(t)
    if promo:
        return ("Y llegas en buen momento: hasta el 31 de diciembre tengo *cupos de fin de año con todo incluido* "
                "para liposucción y aumento mamario ✨ " + _PEDIDO_CAMPANA)
    if hoy.month == 12:
        return (f"Aprovecha este cierre de año para dejar lista tu valoración y empezar el {hoy.year + 1} con tu cirugía en agenda ✨ "
                + _PEDIDO_CAMPANA)
    if hoy.month == 1:
        return "Empieza el año con tu valoración lista ✨ " + _PEDIDO_CAMPANA
    return _PEDIDO_CAMPANA


def aplicar_campana(respuesta, history, texto, hoy=None):
    """Respuesta del bot en una conversación de campaña: si ya dijo la cirugía y aún no dejó datos, la explicación corta
    + el gancho + el pedido de datos (en lugar de la invitación y las preguntas de orientación). Si no aplica, igual."""
    if not respuesta or not campana_de(history):
        return respuesta
    bots = [m.get('content') or '' for m in history if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
    if any('<<<NOTIFY' in b or _PEDIDO_CAMPANA[:30] in b for b in bots) or re.search(r'nombre completo|<<<NOTIFY', respuesta, re.I):
        return respuesta   # ya dejó datos, ya se le pidieron o el bot ya los está pidiendo
    if re.search(r'\d{7,}', re.sub(r'\D', '', texto or '') or ''):
        return respuesta   # está dejando su número
    usuarios = [m.get('content') for m in history if m.get('role') == 'user' and isinstance(m.get('content'), str)
                and '[Comentó en una publicación de Instagram' not in m['content']] + [texto or '']
    pidio = ' '.join(_sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', u or '').lower()) for u in usuarios)
    if not _RE_CX_CAMPANA.search(pidio):
        return respuesta   # todavía no dice qué cirugía: el bot le sigue preguntando
    # Se quitan las preguntas de orientación y la invitación (asesoría / valoración): el pedido de datos va al final, una vez
    lineas = [l for l in respuesta.split('\n') if '?' not in l and not l.startswith(CIERRE_SUAVE[:25])
              and not re.search(r'asesor[ií]a virtual gratuita|valoraci[oó]n con el dr', l, re.I)]
    if not any('http' in l for l in lineas):   # «Aquí te dejo resultados 👇» sin las fotos no sirve
        lineas = [l for l in lineas if not re.search(r'aqu[ií] te dejo', l, re.I)]
    cuerpo = re.sub(r'\n{3,}', '\n\n', '\n'.join(lineas)).strip() or '¡Buena elección! 💙'
    return cuerpo + '\n\n' + imagenes_campana(pidio, hoy) + gancho_campana(pidio, hoy)


def imagenes_campana(pidio, hoy=None):
    """(13-dic, Dr.) Lipo o aumento en una campaña mientras dura la promo: la MISMA imagen de los 10 cupos que se manda
    por WhatsApp (MedFiles convierte la línea marcada en imagen en el DM de Instagram). '' si no aplica."""
    hoy = hoy or (_dt.now(_tz.utc) - _td(hours=5)).date()
    t = _sin_tildes((pidio or '').lower())
    if hoy.isoformat() > _PROMO_HASTA or _es_otra_cx(t) or not _RE_LIPO_MAMO.search(t):
        return ''
    cx = []
    if re.search(r'lipo|grasa|abdomen|barriga|cintura', t):
        cx.append(_PROMO_LIPO)
    if re.search(r'mamo|seno|busto|pecho|mama|implante|protesis|aumento', t):
        cx.append(_PROMO_MAMO)
    return ''.join(f"{_PROMO_MARCA_IMG} · {c}: {_PROMO_IMG[c]}\n\n" for c in cx)

_FX_CACHE = {'tasas': {}, 'hasta': 0.0}
# (8-dic, Dr.) Pacientes de México preguntan «¿cuánto en pesos mexicanos?»: además de dólares, su moneda
_MONEDAS = {'MXN': ('MX$', r'mexican|\bmxn\b|pesos? (de )?m[eé]xico'),
            'EUR': ('€', r'\beuros?\b|\beur\b')}
_PREFIJO_MONEDA = {'52': 'MXN', '34': 'EUR'}


def tasa_usd(moneda):
    """Cuántas unidades de la moneda vale 1 dólar (open.er-api.com, gratis, caché 6 h). 0 si no se pudo."""
    if not (_FX_CACHE['tasas'] and _FX_CACHE['hasta'] > time.time()):
        try:
            req = urllib.request.Request('https://open.er-api.com/v6/latest/USD', headers={'User-Agent': 'BOT440/1.0'})
            with urllib.request.urlopen(req, timeout=6) as r:
                _FX_CACHE.update(tasas=json.loads(r.read()).get('rates') or {}, hasta=time.time() + 6 * 3600)
        except Exception as e:
            print(f"[CX] tasas error: {e}", flush=True)
    return float(_FX_CACHE['tasas'].get(moneda) or 0)


def moneda_local(telefono, history=None, texto=''):
    """'MXN'/'EUR' si la persona pidió esa moneda o escribe desde ese país; None si no."""
    dicho = ' '.join(m.get('content', '') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)) + ' ' + (texto or '')
    for cod, (_, rx) in _MONEDAS.items():
        if re.search(rx, dicho, re.I):
            return cod
    t = re.sub(r'\D', '', str(telefono or '').split('@')[0])
    if 11 <= len(t) <= 13:
        for pref, cod in _PREFIJO_MONEDA.items():
            if t.startswith(pref):
                return cod
    return None


def _en_local(usd, local):
    """« · MX$ 18.000» (aprox.) o '' si no hay moneda/tasa."""
    tasa = tasa_usd(local) if local else 0
    if not tasa:
        return ''
    v = usd * tasa
    paso = 1000 if v >= 100_000 else (100 if v >= 10_000 else 10)
    return f" · {_MONEDAS[local][0]} {round(v / paso) * paso:,.0f}".replace(',', '.')


def es_internacional(telefono, history=None, texto=''):
    """Escribe desde otro país: llegó por la pauta internacional o su número no es de Colombia (+57)."""
    t = re.sub(r'\D', '', str(telefono or '').split('@')[0])
    if 11 <= len(t) <= 13 and not t.startswith('57'):
        return True
    primero = next((m.get('content') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)), texto or '')
    return any(k in _sin_tildes(primero or '') for k in _INTER_KW)


def ajustar_internacional(texto, local=None):
    """A quien está en otro país: la valoración con el Dr. solo virtual, a US$ 50 (precio fijo del Dr. para el exterior, 22-nov-2026), y cada precio con su valor en dólares."""
    texto = re.sub(r'[Pp]resencial \*\$250\.000\* · [Vv]irtual \*\$160\.000\*', 'Virtual *US$ 50*, por videollamada desde tu país', texto)
    texto = re.sub(r'presencial \*\$250\.000\* o virtual \*\$160\.000\*', 'virtual *US$ 50*, por videollamada desde tu país', texto)
    texto = re.sub(r'[Ii]n person \*COP 250,000\* · [Vv]irtual \*COP 160,000\*', 'Virtual *US$ 50*, by video call from your country', texto)
    # (25-nov) La consulta virtual del exterior es US$ 50 fijo: el «$160.000 (aprox. US$ 40)» que escriba la IA → US$ 50
    texto = re.sub(r'\*?\$\s?160\.000\*?(\s*\((?:aprox\.?|aproximadamente)?\s*US\$\s?\d+\))?', '*US$ 50*', texto)
    # (25-nov) agregar_usd borra los dólares que escribe la IA: se protege el US$ 50 del sistema (antes quedaba
    # «Valoración con el Dr., por videollamada desde tu país)» sin precio)
    # (8-dic, caso Maty) «*$950 MXN (US$ 50)*» que escribe la IA para la consulta → el US$ 50 del sistema
    texto = re.sub(r'(?:aproximadamente\s*)?\*?(?:MX\$|\$|€)?\s*[\d.,]+\s*(?:MXN|pesos mexicanos|EUR|euros)\*?\s*\(?\s*(?:aprox\.?\s*)?(?:USD|US\$)\s*50\s*\)?\*?',
                   '*US$ 50*', texto, flags=re.I)
    texto = texto.replace('*US$ 50*', '\x00VALEXT\x00')
    texto = agregar_usd(texto, local)
    # Si aun así quedó «la valoración … cuesta.» sin valor, va el US$ 50
    texto = re.sub(r'(valoraci[oó]n[^\n]{0,60}?\b(?:cuesta|vale|es de))(?:\s+aproximadamente)?\s*[*$]*\s*(?=[.,\n])', lambda m: m.group(1) + ' \x00VALEXT\x00', texto, flags=re.I)
    _ext = _en_local(50, local)
    return texto.replace('\x00VALEXT\x00', f'*US$ 50*{" (aprox." + _ext[2:] + ")" if _ext else ""}')


_RE_DOLARES = re.compile(r'd[oó]lar|\busd\b|us\s*\$|\bu\$', re.I)


def pide_dolares(history, texto=''):
    """(24-nov) Preguntó por dólares en algún momento («¿Dólares?», «¿cuánto en USD?»)."""
    dicho = ' '.join(m.get('content', '') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str))
    return bool(_RE_DOLARES.search(dicho + ' ' + (texto or '')))


_RE_USD_DE_LA_IA = re.compile(
    r',?\s*\(?(?:lo que equivale|que equivale|equivalente|equivale|aproximadamente|aprox\.?|unos|alrededor de|cerca de)?'
    r'[^.\n$]{0,30}?\*?(?:USD|US\$|U\$)\s*\$?\s*[\d.,]+\*?'
    r'(?:\s*y\s*\*?(?:USD|US\$|U\$)\s*\$?\s*[\d.,]+\*?)?(?:\s*respectivamente)?\)?', re.I)


_RE_OTRA_MONEDA_IA = re.compile(
    r',?\s*\(?(?:lo que equivale a|que equivale a|equivalente a|equivale a|aproximadamente|aprox\.?|unos|alrededor de|cerca de)?\s*'
    r'\*?(?:MX\$|\$|€)?\s*[\d.,]+\s*(?:MXN|pesos mexicanos|EUR|euros)\*?'
    r'(?:\s*\(?(?:aprox\.?\s*)?(?:USD|US\$)\s*[\d.,]+\)?\*?)?\)?', re.I)


def agregar_usd(texto, local=None):
    """Cada precio en pesos con su valor aproximado en dólares al lado (TRM del día).
    Los dólares que haya escrito la IA se quitan (los calcula mal); quedan solo los del sistema."""
    trm = trm_hoy()
    if trm:
        # (8-dic, caso Maty) La IA también convertía a pesos mexicanos y al borrar sus dólares quedaba «cuesta aproximadamente *$.»:
        # se borra completa su conversión a otra moneda («*$950 MXN (US$ 50)*», «unos 900 pesos mexicanos»)
        texto = _RE_OTRA_MONEDA_IA.sub('', texto)
        texto = _RE_USD_DE_LA_IA.sub('', texto)
        def _usd(m):
            valor = float(re.sub(r'[^\d]', '', m.group(2)) or 0)
            if valor < 100_000 or re.match(r'\*?\s*\(?\s*(aprox|about|≈|~)?\.?\s*US\$', texto[m.end():m.end() + 25], re.I):
                return m.group(0)
            paso = 100 if valor >= 10_000_000 else 10
            usd = round(valor / trm / paso) * paso
            return f"{m.group(0)} (aprox. US$ {usd:,.0f}".replace(',', '.') + _en_local(valor / trm, local) + ")"
        texto = re.sub(r'(\$\s*)(\d{1,3}(?:\.\d{3}){1,})\*?(?:\s*pesos(?:\s+colombianos)?\*?|\s*\(pesos colombianos\))?', _usd, texto)
    return texto


# "Videollamada con el doctor/médico" es la valoración virtual; "videollamada con la asesora" es la asesoría.
# Solo "videollamada" (sin decir con quién) se pregunta: menú 1 o 2.
VIDEO_DOCTOR = r'\bvide?o ?llamada\b[^.?!\n]{0,25}\b(dr\.?|doc|doctor|m[eé]dico|cirujano|gio)\b'
VIDEO_ASESORA = r'\bvide?o ?llamada\b[^.?!\n]{0,25}\b(asesora|coordinadora?)\b'

# Nombres de hombre comunes que no terminan en "o" (los que terminan en "o" ya cuentan, salvo estos de mujer)
_NOMBRES_HOMBRE = set('''jose luis juan carlos andres miguel angel jesus daniel david rafael manuel jorge oscar
cesar victor hector edgar edwin fabian sebastian julian adrian ruben esteban felipe nicolas samuel gabriel isaac abel
joel ismael nestor william wilson jhon john jair yair james kevin brayan bryan steven stiven michael cristian christian
elkin heiner jaime jonathan jhonatan eduar edgardo dairo wilmer alexander alex omar walter hernan german ivan leonel
moises noel raul saul tomas joaquin martin agustin sergio'''.split())
_NOMBRES_MUJER_EN_O = {'rosario', 'consuelo', 'amparo', 'socorro', 'rocio', 'rocío', 'pilar', 'carmen'}


def _es_hombre(history, mensaje):
    """Hombre si lo dice ("soy hombre") o si su nombre (perfil de WhatsApp) es de hombre."""
    dicho = ' '.join(m.get('content', '') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str))
    dicho += ' ' + (mensaje or '')
    if re.search(r'\b(soy (un )?hombre|soy masculino|soy var[oó]n|ginecomastia)\b', dicho, re.I):
        return True
    if re.search(r'\b(soy mujer|embarazad|lactando|mis senos|mamoplastia|pexia)\b', dicho, re.I):
        return False
    m = re.search(r'\[\d+\|([^\]]+)\]', dicho)
    nombre = _sin_tildes(((m.group(1) if m else '').strip().split() or [''])[0].lower())
    if not nombre:
        return False
    return nombre in _NOMBRES_HOMBRE or (nombre.endswith('o') and nombre not in _NOMBRES_MUJER_EN_O)


_RE_GRASA_SENOS = re.compile(r'(tra[ns]{1,2}plant\w*|transferencia|grasa|lipoinjert\w*|lipotransf\w*)\W+(?:\w+\W+){0,3}?(mamari\w*|senos?|busto|pechos?)', re.I)
_RE_GLUTEO = re.compile(r'gl[uú]te|nalga|\bcola\b|pompis|trasero|cadera', re.I)
NOTA_GRASA_SENOS = ("💡 Si lo que buscas es *aumentar los senos con tu propia grasa* (lipotransferencia mamaria), también se puede: "
                    "da un aumento *más discreto y natural*. En tu *asesoría virtual gratuita* te explicamos qué te conviene más: "
                    "implantes, tu propia grasa o una combinación 😊")


def _grasa_a_senos(history, mensaje):
    """(25-nov) «Lipoescultura y trasplantes mamarios»: la grasa va a los SENOS, no a los glúteos."""
    dicho = ' '.join(m.get('content', '') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str))
    dicho = _sin_tildes(dicho + ' ' + (mensaje or ''))
    return bool(_RE_GRASA_SENOS.search(dicho)) and not _RE_GLUTEO.search(dicho)


def ajustar_respuesta_cx(texto, history, mensaje_paciente, pedir_celular=False):
    """Aplica las reglas del guion que no deben depender de la IA:
    - no repetir la bienvenida si ya hubo conversación;
    - no prometer resultados;
    - no mencionar tecnologías (con costo adicional) si el paciente no preguntó por ellas;
    - agregar el bloque aprobado del siguiente paso la primera vez que se invita a resolver dudas."""
    if not texto:
        return texto
    # Fichas fijas de procedimientos (formato ✅ aprobado)
    precio = ''
    if '<<<FICHA:' in texto:
        # Saludo corto de la IA (si lo hay) + fichas en orden + la pregunta aprobada; lo demás que escriba la IA se descarta
        intro = texto.split('<<<FICHA:', 1)[0].strip()
        intro = intro if len(intro) <= 350 else ''
        intro = re.sub(r'[:,]?\s*(te cuento|aqu[ií] (va|tienes)|esta es)[^.!\n]*[:.]?\s*$', '', intro, flags=re.I).strip()
        fichas = [m.group(0) for m in re.finditer(r'<<<FICHA:[a-z_]+>>>', texto)]
        _nota_senos = False
        if '<<<FICHA:lipotransferencia>>>' in fichas and _grasa_a_senos(history, mensaje_paciente):
            fichas = [f for f in fichas if f != '<<<FICHA:lipotransferencia>>>']
            if '<<<FICHA:mamoplastia_aumento>>>' not in fichas:
                fichas.append('<<<FICHA:mamoplastia_aumento>>>')
            texto = texto.replace('<<<FICHA:lipotransferencia>>>', '<<<FICHA:mamoplastia_aumento>>>')
            _nota_senos = True
        cuerpo, hubo_ficha = expandir_fichas('\n\n'.join(fichas))
        if _nota_senos:
            cuerpo += '\n\n' + NOTA_GRASA_SENOS
        # Si en este mensaje pregunta el precio, se responde primero (antes la ficha lo tapaba y el paciente se iba)
        precio = bloque_precio(re.findall(r'<<<FICHA:([a-z_]+)>>>', texto)) if pide_precio(mensaje_paciente) else ''
        if precio:
            intro = precio + '\n\nTe cuento un poco más de la cirugía:'
        if hubo_ficha:
            texto = ((intro + '\n\n') if intro else '') + cuerpo + \
                '\n\n¿Tienes alguna *pregunta o duda* que te pueda resolver antes de dar el siguiente paso? 😊'
        else:
            texto = re.sub(r'<<<FICHA:[a-z_]+>>>', '', texto)
    hubo_bot = any(m.get('role') == 'assistant' for m in (history or []))
    previos = '\n'.join(m.get('content', '') for m in (history or []) if m.get('role') == 'assistant')
    # Pide presupuesto/precio sin decir de qué cirugía → se le pregunta cuál (antes no se entendía y solo salía el cierre)
    _dicho_total = ' '.join([m.get('content', '') for m in (history or []) if m.get('role') == 'user'
                             and isinstance(m.get('content'), str)] + [mensaje_paciente or ''])
    if _RE_PIDE_PRESUPUESTO.search(mensaje_paciente or '') and not _RE_ALGUN_PROC.search(_dicho_total) \
            and not RE_LO_PIENSA.search(mensaje_paciente or '') \
            and not re.search(r'valoraci|consulta|asesor|financ|cuota|pago', mensaje_paciente or '', re.I) \
            and not re.search(r'nombre completo', previos, re.I) \
            and PREGUNTA_PRESUPUESTO[:70] not in previos:   # (4-dic) ya se le preguntó: no se repite, responde la IA
        return (BIENVENIDA_CABEZA + '\n\n' + PREGUNTA_PRESUPUESTO) if not hubo_bot else PREGUNTA_PRESUPUESTO
    lineas = texto.split('\n')
    # Quita el saludo/bienvenida que haya escrito la IA (la bienvenida la pone el código)
    # Solo líneas con el formato de la bienvenida (con su emoji); si el paciente PREGUNTA por turismo,
    # dónde operamos o la experiencia del Dr., la respuesta no se borra.
    _RE_SALUDO = (r'(bienvenid|centro de atenci[oó]n|te atiende el asistente|te est[aá] atendiendo|'
                  r'^\s*👨‍⚕️\s*\*?cirujano|^\s*🏅|^\s*⭐\s*\*?m[aá]s de|^\s*✨\s*\*?#labelleza440|'
                  r'^\s*📍\s*operamos en|^\s*🌎|^\s*✈️\s*\*?planes de turismo|^\s*¡?hola!?\s*💙?\s*$)')
    while lineas and (not lineas[0].strip() or re.search(_RE_SALUDO, lineas[0], re.I)):
        lineas.pop(0)
    texto = '\n'.join(lineas)
    texto = re.sub(r'^\s*[-—_*]{3,}\s*$', '', texto, flags=re.M)   # separadores tipo "---"
    texto = re.sub(r'\*\*([^*\n]+)\*\*', r'*\1*', texto)   # negrita de WhatsApp es *texto*, no **texto**
    texto = _RE_PROMESA.sub('', texto)
    # (8-dic) «es ideal para ti» suena a diagnóstico (eso lo dice el Dr. en la valoración); la ficha aprobada «Por lo general es ideal para ti si» se respeta
    texto = re.sub(r'\bes (perfect[ao]|lo mejor|(?<!general es )ideal)(?= para ti)( para ti)?(?! si\b)', 'puede ser una excelente opción', texto, flags=re.I)
    if not _RE_TECNO.search(mensaje_paciente or ''):
        # Elimina las frases que mencionan tecnologías si el paciente no preguntó por ellas
        # (línea por línea; las líneas 🔬 de las fichas aprobadas se respetan)
        nuevas = []
        for linea in texto.split('\n'):
            if '🔬' in linea or not _RE_TECNO.search(linea):
                nuevas.append(linea)
                continue
            frases = [f for f in re.split(r'(?<=[.!?])\s+', linea) if not _RE_TECNO.search(f)]
            if frases:
                nuevas.append(' '.join(frases))
        texto = '\n'.join(nuevas)
    if ('pregunta o duda' in texto and 'Tu siguiente paso puede ser' not in texto
            and 'Tu siguiente paso puede ser' not in previos):
        texto = texto.rstrip() + '\n\n' + BLOQUE_SIGUIENTE_PASO
    # Explicó la asesoría → cerrar invitando a agendarla (no con "¿alguna otra duda?")
    if re.search(r'asesor[ií]a virtual gratuita', texto, re.I) and re.search(r'resuelve.*todas tus dudas', texto, re.I | re.S) \
            and 'Tu siguiente paso puede ser' not in texto:
        texto = re.sub(r'\n*¿(alguna|tienes alguna) otra duda\?\s*😊?\s*$', '', texto.rstrip(), flags=re.I)
        if not re.search(r'te gustar[ií]a agendar', texto, re.I):
            texto += '\n\n¿Te gustaría agendar tu *asesoría virtual gratuita*? 😊'
        texto = re.sub(r'(te gustar[ií]a agendar[^?\n]*\?)\s*🤖', r'\1 😊', texto, flags=re.I)
    # El paciente pide directamente la valoración/consulta o la asesoría → directo al pedido de datos, sin más preguntas
    _msg = mensaje_paciente or ''
    _es_pregunta = '?' in _msg or re.search(r'\b(cu[aá]nto|precio|valor|qu[eé] es|c[oó]mo es|incluye)\b', _msg, re.I)
    # También en el primer mensaje ("Buenos días, quisiera agendar una cita de consulta en Bogotá, virtual o presencial")
    if not _es_pregunta and '<<<NOTIFY' not in texto and not re.search(r'nombre completo', texto, re.I):
        if re.search(VIDEO_ASESORA, _msg, re.I):
            texto = 'asesoría virtual · nombre completo · ciudad'
        elif re.search(r'\b(valoraci[oó]n|consulta(r)? (con|del|para|presencial|virtual|en)|cita (con|de consulta|de valoraci|presencial|virtual)'
                     r'|(agendar|pedir|sacar|solicitar|quiero|quisiera|necesito)[^.?!\n]{0,30}\bconsulta\b)', _msg, re.I) \
                or re.search(VIDEO_DOCTOR, _msg, re.I):
            texto = 'valoración · nombre completo · ciudad'
        elif re.search(r'asesor[ií]a', _msg, re.I):
            texto = 'asesoría virtual · nombre completo · ciudad'
    # Lead caliente sin decir cuál: escoge asesoría o valoración y deja los datos en el mismo mensaje
    from core.pasos_cx import quiere_agendar
    _caliente = quiere_agendar(_msg)
    if _caliente and '<<<NOTIFY' not in texto and not re.search(r'nombre completo', previos, re.I) \
            and not re.search(r'nombre completo', texto, re.I) and not re.search(r'asesor[ií]a|valoraci|consulta', texto[:30], re.I):
        texto = 'agendar · elegir'
    # Ya se pidieron los datos y el paciente hace otra pregunta: se responde la pregunta y se recuerda en corto
    # (no se repite el pedido completo, que borraría la respuesta)
    _elige = (not _es_pregunta) and re.search(r'\b(valoraci[oó]n|consulta(r)? (con|del|para)|cita con|asesor[ií]a)\b', mensaje_paciente or '', re.I)
    if re.search(r'nombre completo', previos, re.I) and not re.search(r'ya eres parte de #labelleza440|<<<NOTIFY', previos, re.I) and '<<<NOTIFY' not in texto and not _elige:
        lineas_r = []
        for l in texto.split('\n'):
            if re.search(r'(d[eé]jame|nombre completo|tus datos|nuestra (asesora|coordinadora)[^\n]{0,30}te contactar|estás list[ao] para ser parte)', l, re.I):
                break
            lineas_r.append(l)
        while lineas_r and (not lineas_r[-1].strip() or '?' in lineas_r[-1]):
            lineas_r.pop()
        respuesta = '\n'.join(lineas_r).strip()
        respuesta = re.sub(r'^¡?excelente decisi[oó]n!?\s*💙?\s*', '', respuesta, flags=re.I).strip()
        respuesta = _RE_PROMESA.sub('', re.sub(r'\*\*([^*\n]+)\*\*', r'*\1*', respuesta))
        if not re.search(r'(asesora|coordinadora)[^\n]*orienta', respuesta, re.I):
            respuesta = re.sub(r'[^.!\n]*\b(el )?dr\.? gio\b(?:dr\.|[^.!\n])*?\b(defin|eval[uú]|confirm|determin|indic)\w*(?:dr\.|[^.!\n])*?valoraci[oó]n(?:\bdr\.|[^.!\n])*[.!]?(\s*👨‍⚕️)?',
                               ' En tu *asesoría virtual gratuita* nuestra *coordinadora de cirugía plástica* te orienta según tu caso, y el Dr. Gio lo confirma en tu valoración 👨‍⚕️',
                               respuesta, count=1, flags=re.I).replace('  ', ' ').strip()
        # Sigue preguntando sin dejar los datos: misma estructura de siempre (¿alguna duda? + siguiente paso)
        if len(respuesta) <= 15 or re.search(r'nombre completo', respuesta, re.I):
            return CIERRE_DUDAS
        return re.sub(r'\n{3,}', '\n\n', respuesta + "\n\n" + CIERRE_DUDAS).strip()
    # Pedido de datos: texto fijo aprobado (#LAbelleza440 + "nuestra asesora te contactará" + correo sin "opcional")
    if re.search(r'nombre completo', texto, re.I) and re.search(r'ciudad', texto, re.I) and '<<<NOTIFY' not in texto:
        valoracion = bool(re.search(r'valoraci[oó]n', texto, re.I)) and not re.search(r'asesor[ií]a virtual', texto, re.I)
        # Lo que pidió la paciente manda (la IA a veces lo dice en la bienvenida, que se reemplaza por la aprobada):
        # "consulta" / "videollamada con el doctor" = valoración; "asesoría" / "videollamada con la asesora" = asesoría
        if re.search(r'\b(valoraci[oó]n|consulta)\b', _msg, re.I) or re.search(VIDEO_DOCTOR, _msg, re.I):
            valoracion = not (re.search(r'asesor[ií]a', _msg, re.I) or re.search(VIDEO_ASESORA, _msg, re.I))
        elif re.search(r'asesor[ií]a', _msg, re.I) or re.search(VIDEO_ASESORA, _msg, re.I):
            valoracion = False
        dicho = ' '.join([m.get('content', '') for m in (history or []) if m.get('role') == 'user'] + [mensaje_paciente or ''])
        modalidad = 'virtual' if re.search(r'\bvirtual\b', dicho, re.I) or re.search(VIDEO_DOCTOR, dicho, re.I) else 'presencial' if re.search(r'\bpresencial\b', dicho, re.I) else ''
        if re.search(r'\bvirtual\b[^.\n]{0,15}\bo\b[^.\n]{0,15}\bpresencial\b|\bpresencial\b[^.\n]{0,15}\bo\b[^.\n]{0,15}\bvirtual\b', mensaje_paciente or '', re.I):
            modalidad = ''   # "virtual o presencial": aún no decide → se le pregunta
        listo = 'listo' if (_es_hombre(history, mensaje_paciente) or re.search(r'\b(listo para|el pr[oó]ximo|bienvenido)\b', texto, re.I)) else 'lista'
        explica = ''
        if not valoracion:
            explica = ("En tu *asesoría virtual gratuita* 💻, nuestra *coordinadora de cirugía plástica* te atiende por videollamada, "
                       "desde donde estés y *sin ningún compromiso*:\n"
                       "✅ Resuelve *todas tus dudas* con calma\n"
                       "✅ Te orienta sobre el *procedimiento ideal* para ti\n"
                       "✅ Te explica el *valor*, las *formas de pago* y la *financiación*\n"
                       "✅ Te cuenta cómo sería *tu proceso paso a paso*\n"
                       f"✅ Te ayuda a *agendar tu valoración* con el Dr. Gio cuando estés {listo}\n\n")
        else:
            explica = ("En tu *valoración con el Dr. Gio* 👨‍⚕️, el Dr. *evalúa tu caso personalmente*:\n"
                       "✅ Revisa tu cuerpo y tus expectativas\n"
                       "✅ Te indica la *técnica ideal* para ti\n"
                       "✅ Resuelve *todas tus dudas médicas*\n"
                       "✅ Te entrega tu *plan quirúrgico y cotización* personalizada\n\n"
                       "💰 *Presencial:* $250.000 · 💻 *Virtual:* $160.000\n"
                       "📍 *Consulta presencial:* Barranquilla (Carrera 47 #79-191) · Bogotá (Clínica Intercirugías) · Medellín (Clínica AC Quirófanos)\n\n")
        texto = (("¡Excelente decisión! 💙\n\n" + explica) if explica else "¡Listo! 💙 ") + (f"*¿Estás {listo} para ser parte de #LAbelleza440?* ✨\n\n"
                 "Déjame estos datos y *nuestra " + ("coordinadora de cirugía plástica" if valoracion else "coordinadora") + " te contactará por aquí* para agendar tu "
                 + ((f"*valoración {modalidad} con el Dr. Gio*" if modalidad else "*valoración con el Dr. Gio*") if valoracion else "*asesoría virtual gratuita*") + ":\n"
                 + lineas_datos(history, mensaje_paciente, pedir_celular)
                 + ("\n💻 ¿La prefieres *presencial* o *virtual*?" if valoracion and not modalidad else ""))
    # Si la IA escribió sus propias opciones o su propio cierre, se quitan: el bloque aprobado va una sola vez
    if re.search(r'asesor[ií]a virtual gratuita.*valoraci[oó]n con el dr', texto, re.I | re.S) \
            and not re.search(r'nombre completo|<<<NOTIFY|ya eres parte de #labelleza440', texto, re.I):
        lineas_o = texto.split('\n')
        corte = next((i for i, l in enumerate(lineas_o) if re.search(
            r'(1️⃣|✅\s*\*?asesor[ií]a|siguiente paso|resp[oó]ndeme|alguna otra \*?(pregunta|duda))', l, re.I)), None)
        if corte is not None and corte > 0:
            texto = '\n'.join(lineas_o[:corte]).rstrip()
    # El paciente ya escogió (pide asesoría/valoración/agendar) o la IA le está preguntando presencial o virtual:
    # no se le vuelven a ofrecer las opciones
    _preg = '?' in (mensaje_paciente or '') or re.search(r'\b(cu[aá]nto|precio|valor|qu[eé] es|c[oó]mo es|incluye)\b', mensaje_paciente or '', re.I)
    ya_escogio = bool(not _preg and re.search(r'\b(valoraci[oó]n|asesor[ií]a|consulta|agendar|cita)\b', mensaje_paciente or '', re.I)) or \
        bool(re.search(r'presencial[^?\n]{0,60}virtual[^?\n]{0,20}\?', texto, re.I))
    # Quién define el caso: la asesora orienta (gratis) y el Dr. confirma — nunca solo "el Dr. te evalúa"
    if not re.search(r'nombre completo|<<<NOTIFY', texto, re.I) and not re.search(r'asesor[ií]a virtual gratuita[^\n]*orienta|(asesora|coordinadora)[^\n]*orienta', texto, re.I):
        texto = re.sub(r'[^.!\n]*\b(el )?dr\.? gio\b(?:dr\.|[^.!\n])*?\b(defin|eval[uú]|confirm|determin|indic)\w*(?:dr\.|[^.!\n])*?valoraci[oó]n(?:\bdr\.|[^.!\n])*[.!]?(\s*👨‍⚕️)?',
                       ' En tu *asesoría virtual gratuita* nuestra *coordinadora de cirugía plástica* te orienta según tu caso, y el Dr. Gio lo confirma en tu valoración 👨‍⚕️',
                       texto, count=1, flags=re.I).replace('  ', ' ')
    forzar_cierre = False
    _lt = texto.rstrip().split('\n')
    while _lt and not _lt[-1].strip():
        _lt.pop()
    if _lt and '?' in _lt[-1] and re.search(r'asesor|coordinador', _lt[-1], re.I) and re.search(r'valoraci|dr\.? gio', _lt[-1], re.I):
        _lt.pop()
        texto = '\n'.join(_lt).rstrip()
        forzar_cierre = True
    ultima = next((l for l in reversed(texto.strip().split('\n')) if l.strip()), '')
    orientando = '?' in ultima and not re.search(r'(duda|otra \*?pregunta|siguiente paso|agendar|te cuento)', ultima, re.I)
    # Respuesta a una duda: siempre cierra preguntando por más dudas y nombrando el siguiente paso
    if texto != 'agendar · elegir' and hubo_bot and not ya_escogio and (forzar_cierre or not orientando) and not re.search(r'(Tu siguiente paso puede ser|nombre completo|te gustar[ií]a agendar|ya eres parte|'
                                  r'<<<NOTIFY|me cuentas que te interesa|(asesora|coordinadora)[^\n]{0,50}ya tiene tus datos|urgencias|l[ií]nea de emergencia)', texto, re.I):
        lineas_t = texto.rstrip().split('\n')
        while lineas_t and (not lineas_t[-1].strip() or re.search(r'\?\s*\S{0,3}\s*$', lineas_t[-1])
                            and re.search(r'(duda|pregunta|algo m[aá]s|ayudar|siguiente paso)', lineas_t[-1], re.I)):
            lineas_t.pop()
        texto = '\n'.join(lineas_t).rstrip() + '\n\n' + CIERRE_DUDAS
    if texto == 'agendar · elegir':
        texto = mensaje_agendar(mensaje_paciente, pedir_celular, history)
        return (BIENVENIDA_CORTA + '\n\n' + texto) if not hubo_bot else texto
    if not hubo_bot and _caliente and re.search(r'nombre completo', texto, re.I):
        # Primer mensaje y ya pidió agendar (asesoría o valoración): bienvenida corta y de una el pedido de datos
        return re.sub(r'\n{3,}', '\n\n', BIENVENIDA_CORTA + '\n\n' + texto).strip()
    if not hubo_bot:
        # Primer contacto: bienvenida completa siempre. Si la IA solo preguntaba qué le interesa, va la pregunta aprobada.
        resto = re.sub(r'^.*(qu[eé] procedimiento te interesa|qu[eé] te gustar[ií]a mejorar).*$', '', texto, flags=re.I | re.M).strip()
        # Si ya dijo el procedimiento, la IA solo confirma ("Me cuentas que te interesa… ¿Te cuento cómo es…?");
        # la información llega en el siguiente mensaje, cuando responda.
        proc = None
        if len(resto) > 40:
            m = re.search(r'\*([^*\n]{4,60})\*', resto)   # primer término en negrita = el procedimiento
            proc = m.group(1).strip() if m and not re.search(r'pregunta|duda|asesor|valoraci|dr\.? gio|contactar|equipo|mensaje|gracias', m.group(1), re.I) else None
            # (13-dic) Solo si de verdad es una cirugía: «Me cuentas que te interesa la *más volumen*» no
            if proc and not re.search(r'lipo|abdomin|mamo|mastopex|pexia|implante|aument|reducc|explant|glute|bbl|transfer|mommy|rino|'
                                      r'blefar|parpad|papada|lifting|braquio|ginecom|otoplast|bichect|marcaci|cintura|senos|busto',
                                      _sin_tildes(proc.lower())):
                proc = None
        _clave_precio = None
        if proc and pide_precio(mensaje_paciente):
            from core.pasos_cx import clave_de
            _clave_precio = clave_de(mensaje_paciente)
            precio = precio or bloque_precio([_clave_precio])
        if proc and precio:
            # Primer mensaje con la pregunta del precio: el valor de una vez + la ficha aprobada de esa cirugía + el cierre
            _ficha_txt = FICHAS.get(_clave_precio or '') or ''
            texto = (BIENVENIDA_CABEZA + '\n\n' + precio +
                     (('\n\nTe cuento un poco más de la cirugía:\n\n' + _ficha_txt + '\n\n' + CIERRE_DUDAS) if _ficha_txt
                      else '\n\n¿Te cuento cómo es la cirugía y qué opciones tienes para dar el siguiente paso? 😊'))
        elif proc:
            texto = (BIENVENIDA_CABEZA + '\n\n'
                     f"Me cuentas que te interesa la *{proc}* 😊 ¿Te cuento cómo es y qué opciones tienes para dar el siguiente paso?")
        else:
            texto = BIENVENIDA_CABEZA + '\n\n' + (resto if len(resto) > 20 else BIENVENIDA_PREGUNTA)
    return re.sub(r'\n{3,}(?!<<<PARTE)', '\n\n', texto).strip()



def _quitar_suplantacion(texto):
    """(14-dic-2026) Quita el párrafo donde el bot se presenta como persona del equipo («¡Hola, Eva! 💛 Soy Paula García, coordinadora…»)."""
    if not texto or not re.search(r"(?i)\bsoy\s+(?:paula|amalfi|lucero)\b", texto):
        return texto
    t = '\n'.join(ln for ln in texto.split('\n') if not re.search(r"(?i)\bsoy\s+(?:paula|amalfi|lucero)\b", ln))
    t = re.sub(r'\n{3,}', '\n\n', t).strip()
    return t or texto

class BrainCX:
    def __init__(self):
        # WhApi: usa WHAPI_TOKEN_CX si está seteado, si no cae en WHAPI_TOKEN.
        # WhatsApp: WHATSAPP_PROVEEDOR=meta → API oficial (número nuevo, nov-2026); si no, WHAPI (WHAPI_TOKEN_CX o WHAPI_TOKEN).
        _prov = os.environ.get('WHATSAPP_PROVEEDOR', '').strip().lower()
        if _prov == 'zernio':
            from core.zernio_wa import ZernioWAClient
            self.whapi = ZernioWAClient()
        elif _prov == 'meta':
            from core.whatsapp_meta import WhatsAppMetaClient
            self.whapi = WhatsAppMetaClient()
        else:
            self.whapi = WhapiClient(
                token=os.environ.get('WHAPI_TOKEN_CX', os.environ.get('WHAPI_TOKEN', ''))
            )
        # InstagramClient — token se elige según cuenta_receptora en process().
        # Precargamos los tokens disponibles aquí.
        self._ig_tokens = {
            'drgiovannifuentes': (
                os.environ.get('IG_CX_PAGE_ACCESS_TOKEN', '').strip()
                or os.environ.get('IG_PAGE_ACCESS_TOKEN', '')
            ),
            'drgio440': (
                os.environ.get('IG_DRGIO440_TOKEN', '').strip()
                or os.environ.get('IG_CX_PAGE_ACCESS_TOKEN', '').strip()
            ),
        }
        self._ig_accounts = {
            'drgiovannifuentes': os.environ.get('IG_CX_ACCOUNT_ID', '17841400339315123').strip(),
            'drgio440': os.environ.get('DRGIO440_IG_ACCOUNT_ID', '17841476035768675').strip(),
        }
        # Default: @drgiovannifuentes (se sobreescribe en process() según cuenta_receptora)
        ig_cx_token = self._ig_tokens['drgiovannifuentes']
        ig_cx_account = self._ig_accounts['drgiovannifuentes']
        self.instagram = InstagramClient(
            token=ig_cx_token,
            account_id=ig_cx_account,
        )
        self._cuenta_receptora_activa = 'drgiovannifuentes'
        cx_token = os.environ.get('WHAPI_TOKEN_CX', '').strip()  # solo para el log
        self.api_key = os.environ.get('ANTHROPIC_API_KEY', '')
        self.sb_url = os.environ.get('SUPABASE_URL', '').rstrip('/')
        self.sb_key = os.environ.get('SUPABASE_ANON_KEY', '')
        self.history_limit = 30
        print(f"[CX INIT] sb_url={self.sb_url!r} sb_key_len={len(self.sb_key)} "
              f"anth_key_len={len(self.api_key)} cx_token={'custom' if cx_token else 'default'}", flush=True)

    # ------------------------------------------------------------------
    # Supabase helpers
    # ------------------------------------------------------------------
    def _sb_headers(self):
        return {
            'apikey': self.sb_key,
            'Authorization': f'Bearer {self.sb_key}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': _SB_UA,
        }

    def _check_paciente_recurrente(self, sender_id):
        if not self.sb_url or not self.sb_key or not sender_id:
            return None
        try:
            params = (f'telefono=eq.{urllib.parse.quote(sender_id)}'
                      f'&select=nombre,email,servicios_interes,ultimo_contacto'
                      f'&limit=1')
            url = f'{self.sb_url}/rest/v1/pacientes_440?{params}'
            req = urllib.request.Request(url, headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=8) as r:
                rows = json.loads(r.read())
            return rows[0] if rows else None
        except Exception as e:
            print(f"[CX] check_paciente error: {e}", flush=True)
            return None

    def _check_lead_crm(self, sender_id):
        """Lee leads_comerciales buscando asesora_asignada y datos básicos
        del paciente. service_role bypassea RLS."""
        import urllib.request, urllib.parse as _up, json as _json
        crm_url = os.environ.get('SUPABASE_URL_CRM', '').rstrip('/')
        crm_key = os.environ.get('SUPABASE_KEY_CRM', '')
        if not crm_url or not crm_key or not sender_id:
            return None
        try:
            tel = _up.quote(str(sender_id))
            url = (f"{crm_url}/rest/v1/leads_comerciales?telefono=eq.{tel}"
                   f"&select=nombre,asesora_asignada,procedimiento_interes,etapa,bot_pausado"
                   f"&limit=1")
            req = urllib.request.Request(url, headers={
                'apikey': crm_key, 'Authorization': f'Bearer {crm_key}'},
                method='GET')
            with urllib.request.urlopen(req, timeout=5) as r:
                rows = _json.loads(r.read())
            return rows[0] if rows else None
        except Exception as e:
            print(f"[CX] check_lead_crm err: {e}", flush=True)
            return None

    def _already_notified_cx(self, sender_id, canal, hours=24):
        """True si ya hay un saliente con <<<NOTIFY>>> para este sender en
        las últimas N horas."""
        if not self.sb_url or not self.sb_key or not sender_id:
            return False
        try:
            since = (_dt.now(_tz.utc) - _td(hours=hours)).isoformat()
            params = (f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}'
                      f'&canal=eq.{urllib.parse.quote(canal)}'
                      f'&direccion=eq.saliente'
                      f'&mensaje=ilike.*NOTIFY*'
                      f'&mensaje=not.ilike.*urgencia*'
                      f'&created_at=gte.{urllib.parse.quote(since)}'
                      f'&select=created_at&limit=1')
            url = f'{self.sb_url}/rest/v1/conversaciones_440?{params}'
            req = urllib.request.Request(url, headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=5) as r:
                rows = json.loads(r.read())
            return bool(rows)
        except Exception as e:
            print(f"[CX] already_notified err: {e}", flush=True)
            return False

    @staticmethod
    def _extract_name_from_turn(history, text):
        """Si el último msg del bot pidió el nombre y `text` parece un
        nombre real (≥2 letras, sin emojis ni dígitos ni @), devuelve
        el nombre limpio. Si no, None."""
        last_bot = ''
        for m in reversed(history):
            if m.get('role') == 'assistant':
                last_bot = (m.get('content') or '').lower()
                break
        asked = ('nombre' in last_bot and
                 ('?' in last_bot or 'cuál' in last_bot or 'cual' in last_bot
                  or 'cómo te llamas' in last_bot or 'como te llamas' in last_bot))
        if not asked:
            return None
        cand = (text or '').strip().strip('.,!?¿¡')
        if not cand or len(cand) > 60:
            return None
        if '@' in cand or any(ch.isdigit() for ch in cand):
            return None
        letters = sum(1 for ch in cand if ch.isalpha())
        if letters < 2:
            return None
        return cand[:60].title()

    @staticmethod
    def _safe_sender_name(sender_name):
        """sender_name (WhatsApp profile) solo es válido como nombre si
        tiene ≥2 letras. Si es emoji o tel, devolver None."""
        if not sender_name:
            return None
        letters = sum(1 for ch in sender_name if ch.isalpha())
        return sender_name if letters >= 2 else None

    def _upsert_paciente(self, sender_id, nombre=None, email=None,
                         canal=None, servicio=None, sexo=None):
        if not self.sb_url or not self.sb_key or not sender_id:
            return
        try:
            body = {
                'telefono': sender_id,
                'ultimo_contacto': _dt.now(_tz.utc).isoformat(),
            }
            if nombre:
                body['nombre'] = nombre
            if email:
                body['email'] = email
            if sexo:
                body['sexo'] = sexo
            if canal:
                body['canal'] = canal
            if servicio:
                body['servicios_interes'] = [servicio]
            url = f'{self.sb_url}/rest/v1/pacientes_440?on_conflict=telefono'
            headers = self._sb_headers()
            headers['Prefer'] = 'resolution=merge-duplicates,return=minimal'
            data = json.dumps(body).encode()
            req = urllib.request.Request(url, data=data, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                print(f"[CX] upsert_paciente OK status={r.status}", flush=True)
        except Exception as e:
            print(f"[CX] upsert_paciente error: {e}", flush=True)

    # ------------------------------------------------------------------
    # Bloqueo por spam / contenido inapropiado (pacientes_440)
    # ------------------------------------------------------------------
    def _check_bloqueado(self, sender_id):
        """True si bot_bloqueado=true y bloqueado_hasta > NOW(). Si el
        bloqueo expiró, lo limpia y devuelve False. Fail-open en error."""
        if not self.sb_url or not self.sb_key or not sender_id:
            return False
        try:
            params = (f'telefono=eq.{urllib.parse.quote(sender_id)}'
                      f'&select=bot_bloqueado,bloqueado_hasta&limit=1')
            url = f'{self.sb_url}/rest/v1/pacientes_440?{params}'
            req = urllib.request.Request(url, headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=5) as r:
                rows = json.loads(r.read())
            if not rows or not rows[0].get('bot_bloqueado'):
                return False
            hasta_raw = rows[0].get('bloqueado_hasta')
            if not hasta_raw:
                return True
            hasta = _dt.fromisoformat(hasta_raw.replace('Z', '+00:00'))
            if hasta.tzinfo is None:
                hasta = hasta.replace(tzinfo=_tz.utc)
            if hasta > _dt.now(_tz.utc):
                return True
            self._set_bloqueado(sender_id, razon=None, bloquear=False)
            print(f"[CX] bloqueo expirado para {sender_id} — desbloqueado", flush=True)
            return False
        except Exception as e:
            print(f"[CX] check_bloqueado error: {e}", flush=True)
            return False

    def _set_bloqueado(self, sender_id, razon=None, hours=24, bloquear=True):
        if not self.sb_url or not self.sb_key or not sender_id:
            return
        try:
            body = {'telefono': sender_id}
            if bloquear:
                hasta = _dt.now(_tz.utc) + _td(hours=hours)
                body['bot_bloqueado'] = True
                body['bloqueado_hasta'] = hasta.isoformat()
                body['razon_bloqueo'] = razon or 'Contenido inapropiado/spam'
            else:
                body['bot_bloqueado'] = False
                body['bloqueado_hasta'] = None
                body['razon_bloqueo'] = None
            url = f'{self.sb_url}/rest/v1/pacientes_440?on_conflict=telefono'
            headers = self._sb_headers()
            headers['Prefer'] = 'resolution=merge-duplicates,return=minimal'
            data = json.dumps(body).encode()
            req = urllib.request.Request(url, data=data, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                print(f"[CX] set_bloqueado={bloquear} {sender_id} status={r.status}", flush=True)
        except Exception as e:
            print(f"[CX] set_bloqueado error: {e}", flush=True)

    def _es_continuacion(self, sender_id, canal, segundos=20):
        """True si este mensaje llegó pocos segundos después del anterior de la paciente y el bot ya le contestó en medio
        (escribe en pedacitos y la respuesta anterior salió entre los dos)."""
        if not self.sb_url or not self.sb_key:
            return False
        params = (f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}&canal=eq.{urllib.parse.quote(canal)}'
                  f'&direccion=in.(entrante,saliente)&select=direccion,created_at&order=created_at.desc&limit=8')
        try:
            req = urllib.request.Request(f'{self.sb_url}/rest/v1/conversaciones_440?{params}', headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=6) as r:
                filas = json.loads(r.read()) or []
            if len(filas) < 3 or filas[0].get('direccion') != 'entrante':
                return False
            i = 1
            hubo_salida = False
            while i < len(filas) and filas[i].get('direccion') == 'saliente':
                hubo_salida = True
                i += 1
            if not hubo_salida or i >= len(filas):
                return False
            t = lambda f: _dt.fromisoformat(str(f.get('created_at')).replace('Z', '+00:00'))
            return (t(filas[0]) - t(filas[i])).total_seconds() <= segundos
        except Exception as e:
            print(f"[CX] check continuación error (sigue): {e}", flush=True)
            return False

    def _hay_entrante_mas_nuevo(self, sender_id, canal, texto):
        """True si el último mensaje entrante guardado de esta persona no es este (llegó otro después)."""
        if not self.sb_url or not self.sb_key:
            return False
        params = (f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}&canal=eq.{urllib.parse.quote(canal)}'
                  f'&direccion=eq.entrante&select=mensaje&order=created_at.desc&limit=6')
        try:
            req = urllib.request.Request(f'{self.sb_url}/rest/v1/conversaciones_440?{params}', headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=6) as r:
                filas = json.loads(r.read()) or []
            # (13-dic, caso Fanny) Un adjunto que llega justo después ([MEDIA], foto, sticker) no cuenta como «otro mensaje»:
            # el adjunto le cede la respuesta al texto, y si el texto también se la cedía al adjunto, nadie respondía.
            filas = [f for f in filas if (f.get('mensaje') or '').strip() not in ('[MEDIA]', '[IMAGEN]', '[STICKER]')][:1]
            _guardado = (filas[0].get('mensaje') or '').strip() if filas else ''
            # (4-dic) si se corrigió la ortografía, en la base quedó lo que escribió la persona: se compara con ambos
            _validos = {(texto or '').strip(), (getattr(self, '_txt_original', None) or '').strip(),
                        (getattr(self, '_entrante_guardado', None) or '').strip()}
            return bool(filas) and _guardado not in _validos
        except Exception as e:
            print(f"[CX] check entrante nuevo error (sigue): {e}", flush=True)
            return False

    @staticmethod
    def _mensaje_previo_sin_respuesta(history):
        """(14-dic, caso Claudia) El mensaje anterior de la paciente todavía no tiene respuesta (llegaron seguidos, p. ej. dos
        audios): no se usa un atajo con texto fijo; responde la IA una sola vez con todo lo que dijo."""
        return bool(history) and history[-1].get('role') == 'user'

    def _llego_otro_mientras_espera(self, sender_id, canal, text, send, primera_vez):
        """(14-dic, caso Claudia) Los atajos (menú de senos, promo) también esperan un momento: si la paciente manda otro
        mensaje enseguida, se le deja la respuesta a ese (que ve toda la conversación). True = no responder este."""
        if not send or primera_vez or getattr(self, '_apoyo_cron', False):
            return False
        time.sleep(_espera_fragmento(text))
        if self._hay_entrante_mas_nuevo(sender_id, canal, text):
            print(f"[CX] {sender_id}: atajo — llegó otro mensaje después de este, responde ese", flush=True)
            return True
        return False

    def _ultimo_saliente(self, sender_id, canal):
        """Último mensaje que le mandó el bot (para darle contexto a la transcripción de un audio)."""
        if not self.sb_url or not self.sb_key:
            return ''
        params = (f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}&canal=eq.{urllib.parse.quote(canal)}'
                  f'&direccion=eq.saliente&select=mensaje&order=created_at.desc&limit=1')
        try:
            req = urllib.request.Request(f'{self.sb_url}/rest/v1/conversaciones_440?{params}', headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=5) as r:
                filas = json.loads(r.read()) or []
            return re.sub(r'<<<.*?>>>', ' ', (filas[0].get('mensaje') or '') if filas else '', flags=re.S)[:700]
        except Exception:
            return ''

    def _load_history(self, sender_id, canal='cirugia'):
        if not self.sb_url or not self.sb_key:
            return []
        params = (
            f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}'
            f'&canal=eq.{urllib.parse.quote(canal)}'
            f'&direccion=in.(entrante,saliente)'
            f'&select=mensaje,direccion,remitente,created_at'
            f'&order=created_at.desc&limit={self.history_limit}'
        )
        url = f'{self.sb_url}/rest/v1/conversaciones_440?{params}'
        try:
            req = urllib.request.Request(url, headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=8) as r:
                rows = json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = ''
            try: body = e.read().decode()[:300]
            except: pass
            print(f"[CX] sb_get HTTPError {e.code} body={body!r}", flush=True)
            return []
        except Exception as e:
            print(f"[CX] sb_get error: {e}", flush=True)
            return []
        rows = list(reversed(rows or []))
        messages = []
        for row in rows:
            content = (row.get('mensaje') or '').strip()
            if not content:
                continue
            direccion = (row.get('direccion') or '').lower()
            remitente = (row.get('remitente') or '').lower()
            role = 'assistant' if (direccion == 'saliente' or remitente in ('bot', 'asistente', 'sistema')) else 'user'
            messages.append({'role': role, 'content': content})
        # La IA necesita que el historial empiece con el paciente. Si el primer mensaje fue nuestro
        # (conversación iniciada por el equipo o por el bot), se conserva y se antepone un marcador,
        # así el bot sabe que ya escribió y no repite la bienvenida.
        if messages and messages[0]['role'] != 'user':
            messages.insert(0, {'role': 'user', 'content': '(El Centro de Atención le escribió primero a esta persona.)'})
        collapsed = []
        for m in messages:
            if collapsed and collapsed[-1]['role'] == m['role']:
                collapsed[-1]['content'] += '\n' + m['content']
            else:
                collapsed.append(dict(m))
        print(f"[CX] loaded {len(collapsed)} history msgs", flush=True)
        return collapsed

    def _save_message(self, sender_id, sender_name, mensaje, direccion, remitente,
                      canal='cirugia', cuenta_receptora=None):
        if not self.sb_url or not self.sb_key or not mensaje:
            return
        if direccion == 'entrante' and getattr(self, '_no_guardar_entrante', False):
            return
        # (4-dic) Mensaje de la persona corregido de ortografía para el bot: en MedFiles queda como lo escribió
        if direccion == 'entrante' and getattr(self, '_txt_corregido', None) and mensaje == self._txt_corregido:
            mensaje = self._txt_original
        # Para instagram_cx inferir cuenta_receptora automáticamente.
        # Usa self._cuenta_receptora_activa si está disponible (set en process())
        # para distinguir drgio440 de drgiovannifuentes.
        if cuenta_receptora is None and canal == 'instagram_cx':
            cuenta_receptora = getattr(self, '_cuenta_receptora_activa', 'drgiovannifuentes')
        # Para WhatsApp del bot cirugías: marca 'drgio_wa' para que el CRM
        # pueda distinguirlo del bot estética (brain → 440clinic_wa).
        if cuenta_receptora is None and canal in ('whatsapp', 'cirugia'):
            cuenta_receptora = 'drgio_wa'
        body = {
            'contacto_nombre': sender_name or None,
            'contacto_telefono': sender_id,
            'canal': canal,
            'cuenta_receptora': cuenta_receptora,
            'mensaje': mensaje,
            'direccion': direccion,
            'remitente': remitente,
            'leido': direccion == 'saliente',
        }
        # Adjuntar media SOLO a la primera fila entrante de este process() (one-shot).
        if direccion == 'entrante' and getattr(self, '_in_media_url', None):
            body['media_url'] = self._in_media_url
            body['media_tipo'] = self._in_media_tipo or 'image'
            if getattr(self, '_in_media_caption', None):
                body['mensaje'] = self._in_media_caption
            elif mensaje in ('[IMAGEN]', '[MEDIA]', '[STICKER]'):
                body['mensaje'] = '[Imagen]'
            self._in_media_url = None  # consumido
            self._in_media_caption = None
        if direccion == 'entrante':
            # (6-dic) lo que quedó guardado (🎤 transcripción, pie de foto, [Imagen]) para que
            # _hay_entrante_mas_nuevo no lo confunda con «llegó otro mensaje» y deje sin respuesta.
            self._entrante_guardado = body['mensaje']
        headers = self._sb_headers()
        headers['Prefer'] = 'return=minimal'
        try:
            req = urllib.request.Request(
                f'{self.sb_url}/rest/v1/conversaciones_440',
                data=json.dumps(body).encode(), headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                print(f"[CX] sb_insert {direccion}/{remitente} OK status={r.status}", flush=True)
        except urllib.error.HTTPError as e:
            err = ''
            try: err = e.read().decode()[:300]
            except: pass
            print(f"[CX] sb_insert HTTPError {e.code} body={err!r}", flush=True)
        except Exception as e:
            print(f"[CX] sb_insert error: {e}", flush=True)

    # ------------------------------------------------------------------
    # Rotación de asesoras
    # ------------------------------------------------------------------
    def _get_ultima_asesora(self, turno_canal='cirugia'):
        """Lee asesoras_turno para el canal dado. Devuelve el slug en minúsculas."""
        if not self.sb_url or not self.sb_key:
            return None
        url = (f'{self.sb_url}/rest/v1/asesoras_turno'
               f'?canal=eq.{urllib.parse.quote(turno_canal)}&select=ultima_asesora&limit=1')
        try:
            req = urllib.request.Request(url, headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=8) as r:
                rows = json.loads(r.read())
            if rows:
                return (rows[0].get('ultima_asesora') or '').strip().lower() or None
        except Exception as e:
            print(f"[CX] get_ultima_asesora({turno_canal}) error: {e}", flush=True)
        return None

    def _set_ultima_asesora(self, asesora, turno_canal='cirugia'):
        if not self.sb_url or not self.sb_key:
            return
        url = (f'{self.sb_url}/rest/v1/asesoras_turno'
               f'?canal=eq.{urllib.parse.quote(turno_canal)}')
        headers = self._sb_headers()
        headers['Prefer'] = 'return=minimal'
        body = {'ultima_asesora': asesora, 'updated_at': _now_iso()}
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers=headers, method='PATCH')
            with urllib.request.urlopen(req, timeout=8) as r:
                print(f"[CX] set_ultima_asesora({turno_canal})={asesora} OK status={r.status}", flush=True)
        except Exception as e:
            print(f"[CX] set_ultima_asesora({turno_canal}) error: {e}", flush=True)

    def _next_asesora(self, turno_canal='cirugia'):
        """Determina a quién le toca en el canal dado. Devuelve (slug, label, phone)."""
        ultima = self._get_ultima_asesora(turno_canal)
        if ultima in ASESORAS:
            idx = (ASESORAS.index(ultima) + 1) % len(ASESORAS)
        else:
            idx = 0  # default → bibiana
        slug = ASESORAS[idx]
        phone = os.environ.get(ASESORA_ENV[slug], '').strip()
        print(f"[CX] rotación({turno_canal}): ultima={ultima!r} → siguiente={slug!r} phone={'set' if phone else 'MISSING'}", flush=True)
        return slug, ASESORA_LABEL[slug], phone

    # ------------------------------------------------------------------
    # Slot management
    # ------------------------------------------------------------------
    def _check_slots_cx(self, asesora: str, sender_id: str, preferencia: str = 'proximo',
                        dia: str = '', jornada: str = ''):
        """Consulta los slots disponibles vía CHECK_SLOTS_CX_URL.

        FASE 2 — 3-step flow:
          Sin dia/jornada → {paso:"elegir_dia", dias:[...], asesora:...}
          Con dia → {paso:"elegir_jornada", jornadas:[...]}
          Con dia+jornada → {paso:"elegir_hora", slots:[{id,label,...}]}

        Devuelve el dict/list raw de n8n para que _call_claude() lo procese.
        En caso de error devuelve fallback para paso="elegir_hora".
        """
        _FALLBACK = {
            'paso': 'elegir_hora',
            'slots': [
                {'id': 'slot_1', 'label': 'Próximo lunes 10:00 AM', 'asesora_label': asesora.capitalize()},
                {'id': 'slot_2', 'label': 'Próximo martes 11:00 AM', 'asesora_label': asesora.capitalize()},
                {'id': 'slot_3', 'label': 'Próximo miércoles 3:00 PM', 'asesora_label': asesora.capitalize()},
            ],
        }
        url = (os.environ.get('CHECK_SLOTS_CX_URL') or
               os.environ.get('N8N_CHECK_SLOTS_CX') or '').strip()
        if not url:
            print(f"[CX] check_slots_cx — CHECK_SLOTS_CX_URL/N8N_CHECK_SLOTS_CX no configurado, usando fallback", flush=True)
            return _FALLBACK
        body = {'asesora': asesora, 'preferencia': preferencia, 'sender_id': sender_id}
        if dia:
            body['dia'] = dia
        if jornada:
            body['jornada'] = jornada
        payload = json.dumps(body).encode()
        try:
            req = urllib.request.Request(
                url, data=payload,
                headers={'Content-Type': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = json.loads(r.read())
            # FASE 2: dict con campo 'paso'
            if isinstance(raw, dict) and 'paso' in raw:
                paso = raw.get('paso', '')
                if paso == 'elegir_hora':
                    n = len(raw.get('slots', []))
                elif paso == 'elegir_dia':
                    n = len(raw.get('dias', []))
                else:
                    n = len(raw.get('jornadas', []))
                print(f"[CX] check_slots_cx paso={paso!r} n={n} asesora={asesora}", flush=True)
                return raw
            # Legacy: array directo o dict con slots/slots_array
            if isinstance(raw, list):
                slots = raw
            elif isinstance(raw, dict):
                slots = raw.get('slots_array') or raw.get('slots') or []
            else:
                slots = []
            print(f"[CX] check_slots_cx legacy → {len(slots)} slots", flush=True)
            if slots:
                return {'paso': 'elegir_hora', 'slots': slots}
            return _FALLBACK
        except Exception as e:
            print(f"[CX] check_slots_cx error (usando fallback): {e}", flush=True)
            return _FALLBACK

    def _create_event_cx(self, asesora: str, slot_id: str, sender_id: str,
                         sender_name: str = '', slot_label: str = '',
                         iso_start: str = '', iso_end: str = '',
                         correo_paciente: str = '') -> dict:
        """Crea el evento de prediagnóstico vía CREATE_EVENT_CX_URL.
        Devuelve {ok, meet_link, mensaje} si W22-CX está configurado.
        """
        url = (os.environ.get('CREATE_EVENT_CX_URL') or
               os.environ.get('N8N_CREATE_EVENT_CX') or '').strip()
        if not url:
            print(f"[CX] create_event_cx — CREATE_EVENT_CX_URL/N8N_CREATE_EVENT_CX no configurado, usando fallback", flush=True)
            return {'ok': True, 'slot_label': slot_label or slot_id, 'asesora': asesora}
        body = {
            'asesora': asesora,
            'slot_id': slot_id,
            'slot_label': slot_label,
            'sender_id': sender_id,
            'sender_name': sender_name,
            'iso_start': iso_start,
            'iso_end': iso_end,
        }
        if correo_paciente:
            body['correo_paciente'] = correo_paciente
        payload = json.dumps(body).encode()
        try:
            req = urllib.request.Request(
                url, data=payload,
                headers={'Content-Type': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                result = json.loads(r.read())
                print(f"[CX] create_event_cx slot={slot_id} asesora={asesora} → {result}", flush=True)
                return result
        except Exception as e:
            print(f"[CX] create_event_cx error: {e}", flush=True)
            return {'ok': False, 'error': str(e)}

    # ------------------------------------------------------------------
    # Claude
    # ------------------------------------------------------------------
    # Regex de un Meet link real: meet.google.com/xxx-yyyy-zzz (alfanumérico)
    _MEET_LINK_RE = re.compile(
        r'https?://meet\.google\.com/[a-z0-9]{3,4}-[a-z0-9]{3,4}-[a-z0-9]{3,4}',
        re.IGNORECASE)

    def _traducir_en(self, texto, mensaje_paciente='', history=None):
        """Traduce al inglés la respuesta ya armada en español (misma estructura, emojis y formato).
        El turismo médico solo se menciona si la persona preguntó por él. Los precios llevan su valor en dólares."""
        dicho = ' '.join([m.get('content', '') for m in (history or []) if m.get('role') == 'user'] + [mensaje_paciente or ''])
        if not re.search(r'tour|turis|travel|trip|package|all.?inclusive|hotel|recovery house|stay|lodging|accommodation|turismo|todo incluido', dicho, re.I):
            texto = '\n'.join(l for l in texto.split('\n') if not re.search(r'turismo m[eé]dico', l, re.I))
            texto = re.sub(r'\n*Como nos escribes desde [^\n]*', '', texto)
        partes = texto.split('<<<PARTE>>>')
        salida = []
        for parte in partes:
            if not parte.strip():
                continue
            try:
                payload = json.dumps({
                    "model": "claude-haiku-4-5-20251001", "max_tokens": 1200,
                    "system": ("Translate this WhatsApp message from Spanish into natural, warm, professional US English for a "
                               "plastic surgery patient. Keep EXACTLY the same structure, line breaks, emojis and WhatsApp formatting "
                               "(*bold*, _italic_). Keep names, @handles, URLs, RETHUS and #LAbelleza440 unchanged. "
                               "Prices: keep the same COP amounts written as 'COP 17,000,000'. Terms: 'asesoría virtual gratuita' = "
                               "'free virtual consultation'; 'coordinadora de cirugía plástica' = 'patient coordinator'; 'coordinadora' = 'coordinator'; 'valoración con el Dr. Gio' = "
                               "'consultation with Dr. Gio'; 'Centro de Atención' = 'Patient Care Center'; 'Nombre completo' = 'Full name'; "
                               "'Ciudad' = 'City and country'; 'Correo electrónico' = 'Email'; 'Procedimiento de interés' = 'Procedure of interest'. "
                               "Output ONLY the translated message."),
                    "messages": [{"role": "user", "content": parte.strip()}],
                }).encode()
                req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=payload, method="POST", headers={
                    "x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
                    "user-agent": _BROWSER_UA})
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read())
                traducido = ''.join(b.get('text', '') for b in data.get('content', []) if b.get('type') == 'text').strip()
                salida.append(ajustar_respuesta_en(traducido or parte.strip()))
            except Exception as e:
                print(f"[CX] traducción error (se envía en español): {e}", flush=True)
                if isinstance(e, urllib.error.HTTPError):
                    try: revisar_error_ia(e.read().decode()[:400], 'bot-traduccion', e.code)
                    except Exception: pass
                else:
                    revisar_error_ia(str(e), 'bot-traduccion', None)
                salida.append(parte.strip())
        return '\n\n<<<PARTE>>>\n\n'.join(salida) if salida else texto

    def _call_claude(self, messages, sender_id='', sender_name='', forced_slots=None,
                     paciente_ctx=''):
        """Llama a Claude con soporte para tool use (check_slots_cx, create_event_cx).
        Ejecuta el loop completo hasta obtener respuesta de texto final.
        forced_slots: lista de slots pre-cargados (de PASO D Python injection) para <<<SLOTS>>>
        """
        msgs = list(messages)
        max_iterations = 4  # evitar loops infinitos
        last_slots = forced_slots  # FIX: pre-cargar slots si PASO D inyectó
        last_meet_link = ''  # capturado de create_event_cx para validar el texto final

        for iteration in range(max_iterations):
            # Prompt caching: el system prompt largo y estable (CX_SYSTEM) se
            # marca con cache_control para reutilizar la caché entre llamadas
            # (reduce costo ~60-80%). El contexto del paciente (variable) va en
            # un bloque aparte SIN cache para no invalidar el prefijo cacheado.
            system_blocks = [
                {"type": "text", "text": CX_SYSTEM, "cache_control": {"type": "ephemeral"}}
            ]
            system_blocks.append({"type": "text", "text": SENOS_EXPERTO_TXT})
            if _promo_activa():
                system_blocks.append({"type": "text", "text": PROMO_CUPOS_TXT})
            if paciente_ctx:
                system_blocks.append({"type": "text", "text": paciente_ctx})
            payload = json.dumps({
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 900,
                "system": system_blocks,
                "messages": msgs,
                **({"tools": TOOLS_CX} if TOOLS_CX else {}),
            }).encode()
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=payload,
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "anthropic-beta": "prompt-caching-2024-07-31",
                    "content-type": "application/json",
                    "user-agent": _BROWSER_UA,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read())
            except urllib.error.HTTPError as e:
                body = ''
                try: body = e.read().decode()[:400]
                except: pass
                print(f"[CX] Claude HTTPError {e.code} body={body!r}", flush=True)
                revisar_error_ia(body, 'bot-cx', e.code)
                return "Disculpa, tuve un problema técnico. ¿Puedes repetir? 😊"
            except Exception as e:
                print(f"[CX] Claude error: {e}", flush=True)
                revisar_error_ia(str(e), 'bot-cx', None)
                return "Disculpa, tuve un problema técnico. ¿Puedes repetir? 😊"

            stop_reason = data.get('stop_reason', '')
            content = data.get('content', [])

            # Si no hay tool use → extraer texto y terminar
            if stop_reason != 'tool_use':
                text = ''
                for block in content:
                    if block.get('type') == 'text':
                        text += block.get('text', '')
                # FIX 1: si se consultaron slots, añadir bloque <<<SLOTS>>> al texto
                # para que quede guardado en Supabase y Claude lo lea en el próximo turno
                if last_slots:
                    slots_block = '\n<<<SLOTS>>>\n'
                    for i, s in enumerate(last_slots, 1):  # sin límite — todos los slots
                        slots_block += f'slot_{i}: {json.dumps(s, ensure_ascii=False)}\n'
                    slots_block += '<<<END_SLOTS>>>'
                    text += slots_block
                    print(f"[CX] FIX1 — <<<SLOTS>>> appended ({len(last_slots)} slots, sin límite)", flush=True)

                # Validar meet_link en el texto: si Claude inventó un link
                # (no se llamó create_event_cx o devolvió vacío), lo reemplazamos
                # por un mensaje de fallback en vez de mostrar un URL falso.
                _meet_in_text = self._MEET_LINK_RE.search(text)
                if _meet_in_text:
                    _fake_url = _meet_in_text.group(0)
                    if last_meet_link and last_meet_link != _fake_url:
                        text = text.replace(_fake_url, last_meet_link)
                        print(f"[CX] meet_link corregido → {last_meet_link}", flush=True)
                    elif not last_meet_link:
                        # No hubo create_event_cx exitoso → el link es alucinado.
                        text = re.sub(
                            r'🎥[^\n]*meet\.google\.com[^\n]*\n?',
                            '🎥 Te enviaremos el link de la '
                            'videollamada por WhatsApp antes '
                            'de tu cita 💙\n',
                            text)
                        print("[CX] meet_link inventado — reemplazado por fallback", flush=True)
                return text

            # Hay tool use → ejecutar herramientas y continuar loop
            tool_results = []
            for block in content:
                if block.get('type') == 'tool_use':
                    tool_name = block.get('name', '')
                    tool_input = block.get('input', {})
                    tool_use_id = block.get('id', '')
                    print(f"[CX] tool_use iteration={iteration} tool={tool_name} input={tool_input}", flush=True)

                    # Ejecutar la herramienta
                    if tool_name == 'check_slots_cx':
                        # PREDIAG SIN AGENDA: el prediagnóstico ya NO se agenda por el bot
                        # (califica presupuesto → notifica a la asesora, que coordina el horario).
                        # check_slots_cx queda DESACTIVADO. No se muestran días/horarios.
                        print("[CX] check_slots_cx DESACTIVADO (prediag sin agenda)", flush=True)
                        tool_results.append({
                            'type': 'tool_result',
                            'tool_use_id': tool_use_id,
                            'content': json.dumps({
                                'ok': False,
                                'desactivado': True,
                                'mensaje': ('El prediagnóstico ya NO se agenda por el bot. NO muestres '
                                            'días ni horarios. Sigue el flujo de calificación de presupuesto '
                                            'y, si aplica, emite el <<<NOTIFY>>> tipo prediagnostico con el '
                                            'campo presupuesto.'),
                            }, ensure_ascii=False),
                        })
                        continue
                        # ─── código legacy de agendamiento (INACTIVO) ───
                        if self._es_eleccion_valoracion(msgs):
                            print("[CX] check_slots_cx BLOQUEADO — paciente "
                                  "eligió valoración con Dr. Gio (opción 1/2)",
                                  flush=True)
                            tool_result_content = json.dumps({
                                'ok': False,
                                'bloqueado': True,
                                'mensaje': (
                                    'El paciente eligió valoración con '
                                    'Dr. Gio (opción 1 o 2). NO uses '
                                    'check_slots_cx ni muestres horarios. '
                                    'Responde: "¡Perfecto [nombre]! 💙 '
                                    'En breve nuestra coordinadora de cirugía plástica te contactará '
                                    'para coordinar tu valoración con el '
                                    'Dr. Gio. La Belleza 440 ✨" y emite '
                                    'el <<<NOTIFY>>> con tipo: valoracion '
                                    'y opcion_elegida exacta.'),
                            }, ensure_ascii=False)
                            tool_results.append({
                                'type': 'tool_result',
                                'tool_use_id': tool_use_id,
                                'content': tool_result_content,
                            })
                            continue
                        # BUG 1 FIX: SIEMPRE usar rotación — ignorar asesora que Claude proponga.
                        # _next_asesora lee asesoras_turno y devuelve a quien le toca.
                        # El turno avanza solo en _notify_lead (cuando el prediagnóstico se confirma).
                        slug, _, _ = self._next_asesora('cirugia_prediag')
                        asesora = slug
                        print(f"[CX] check_slots_cx: rotación → asesora={asesora!r} (ignorando input de Claude)", flush=True)
                        raw_response = self._check_slots_cx(
                            asesora=asesora,
                            sender_id=tool_input.get('sender_id', sender_id),
                            preferencia=tool_input.get('preferencia', 'proximo'),
                            dia=tool_input.get('dia', ''),
                            jornada=tool_input.get('jornada', ''),
                        )
                        # FASE 2: cuando paso=elegir_hora, guardar slots para <<<SLOTS>>>
                        if isinstance(raw_response, dict):
                            if raw_response.get('paso') == 'elegir_hora':
                                last_slots = raw_response.get('slots', [])
                            elif raw_response.get('paso') == 'elegir_jornada':
                                # FIX 3: forzar que Claude pregunte mañana/tarde
                                raw_response = dict(raw_response)
                                raw_response['_instruccion'] = (
                                    'Debes preguntar al paciente: '
                                    '"¿Prefieres en la mañana ☀️ o en '
                                    'la tarde 🌙?" — NO asumas ni saltes '
                                    'este paso.'
                                )
                        elif isinstance(raw_response, list):
                            last_slots = raw_response  # legacy
                        tool_result_content = json.dumps(raw_response, ensure_ascii=False)

                    elif tool_name == 'create_event_cx':
                        result = self._create_event_cx(
                            asesora=tool_input.get('asesora', ''),
                            slot_id=tool_input.get('slot_id', ''),
                            slot_label=tool_input.get('slot_label', ''),
                            iso_start=tool_input.get('iso_start', ''),
                            iso_end=tool_input.get('iso_end', ''),
                            sender_id=tool_input.get('sender_id', sender_id),
                            sender_name=tool_input.get('sender_name', sender_name),
                            correo_paciente=tool_input.get('correo_paciente', ''),
                        )
                        if isinstance(result, dict):
                            _ml = (result.get('meet_link') or '').strip()
                            if self._MEET_LINK_RE.match(_ml):
                                last_meet_link = _ml
                        tool_result_content = json.dumps(result, ensure_ascii=False)
                    else:
                        tool_result_content = json.dumps({'error': f'Unknown tool: {tool_name}'})

                    tool_results.append({
                        'type': 'tool_result',
                        'tool_use_id': tool_use_id,
                        'content': tool_result_content,
                    })

            # Agregar el turno del asistente (con tool_use) y los resultados al historial
            msgs.append({'role': 'assistant', 'content': content})
            msgs.append({'role': 'user', 'content': tool_results})

        # Si se agota el loop sin texto final
        print(f"[CX] tool_use loop agotado después de {max_iterations} iteraciones", flush=True)
        return "Disculpa, tuve un problema técnico. ¿Puedes repetir? 😊"

    # ------------------------------------------------------------------
    # NOTIFY parsing + envío
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_notify(block):
        out = {}
        for line in (block or '').splitlines():
            line = line.strip()
            if not line or ':' not in line:
                continue
            k, _, v = line.partition(':')
            out[k.strip().lower()] = v.strip()
        return out

    # Ciudades canónicas usadas por _validate_notify_fields y bypass.
    # El orden de detección es por aparición cronológica en el historial,
    # NO por orden de esta lista.
    _CIUDADES_CANONICAS = (
        'barranquilla', 'bogotá', 'bogota', 'medellín', 'medellin',
        'cali', 'cartagena', 'cúcuta', 'cucuta', 'bucaramanga',
        'santa marta', 'pereira', 'manizales', 'ibagué', 'ibague',
        'villavicencio', 'neiva', 'pasto', 'montería', 'monteria',
        'miami', 'new york', 'nueva york', 'panamá', 'panama',
        'venezuela', 'ecuador', 'peru', 'perú', 'mexico', 'méxico',
    )
    _CIUDAD_PATRONES = ('vivo en ', 'soy de ', 'estoy en ', 'ciudad ',
                        'desde ', 'vengo de ', 'somos de ')

    def _ciudad_from_history(self, history):
        """Recorre el historial en orden ASC y devuelve la PRIMERA
        ciudad mencionada por el paciente con contexto explícito
        ('vivo en X', 'soy de X', 'desde X', etc.). Si no hay contexto
        explícito, hace fallback al primer match simple. Devuelve '' si nada."""
        # First pass — con patrones de contexto (más confiable)
        for m in history:
            if m.get('role') != 'user':
                continue
            txt = (m.get('content') or '').lower()
            for pat in self._CIUDAD_PATRONES:
                for c in self._CIUDADES_CANONICAS:
                    if (pat + c) in txt:
                        return c.title()
        # Second pass — primera ciudad mencionada sin contexto
        for m in history:
            if m.get('role') != 'user':
                continue
            txt = (m.get('content') or '').lower()
            # Buscar en orden de aparición, no de la lista
            posiciones = []
            for c in self._CIUDADES_CANONICAS:
                idx = txt.find(c)
                if idx >= 0:
                    posiciones.append((idx, c))
            if posiciones:
                posiciones.sort()
                return posiciones[0][1].title()
        return ''

    # Marcadores de sexo. Solo se usan frases explícitas / autodescriptivas
    # del paciente para evitar falsos positivos (p.ej. "mi esposo" NO implica
    # que el paciente sea hombre).
    _SEXO_HOMBRE_PATRONES = (
        'soy hombre', 'soy un hombre', 'soy masculino', 'sexo masculino',
        'género masculino', 'genero masculino', 'soy varón', 'soy varon',
        'soy chico', 'soy un chico', 'hombre,', 'masculino',
    )
    _SEXO_MUJER_PATRONES = (
        'soy mujer', 'soy una mujer', 'soy femenina', 'sexo femenino',
        'género femenino', 'genero femenino', 'soy chica', 'soy una chica',
        'mujer,', 'femenino', 'femenina',
        'embarazada', 'tuve a mi bebé', 'di a luz', 'cesárea', 'cesarea',
        'estoy lactando',
    )

    def _detect_sexo(self, history, text=''):
        """Detecta sexo del paciente a partir de frases explícitas en el
        historial + el mensaje actual. Devuelve 'hombre', 'mujer' o ''.
        Toma la PRIMERA afirmación explícita en orden cronológico."""
        partes = []
        for m in history:
            if m.get('role') != 'user':
                continue
            c = m.get('content')
            if isinstance(c, str):
                partes.append(c)
        if text:
            partes.append(text)
        for txt in partes:
            low = (txt or '').lower()
            for pat in self._SEXO_HOMBRE_PATRONES:
                if pat in low:
                    return 'hombre'
            for pat in self._SEXO_MUJER_PATRONES:
                if pat in low:
                    return 'mujer'
        return ''

    def _extract_name_from_history(self, history, sender_name):
        """Busca un nombre real del paciente. Prioridad:
        1. Primera frase del paciente del estilo 'me llamo X', 'soy X',
           'mi nombre es X' (más confiable que el sender_name).
        2. Respuesta corta del paciente justo después de pregunta del
           bot sobre nombre.
        3. sender_name (WhApi profile) — solo si tiene ≥2 letras, NO está
           rodeado de emojis/símbolos, y no es un alias TODO-MAYÚSCULAS
           tipo 'TEST', 'USER', etc.
        Devuelve '' si nada confiable."""
        # 1. y 2. Escanear historial
        for i, m in enumerate(history):
            if m.get('role') != 'user':
                continue
            txt = (m.get('content') or '').strip()
            low = txt.lower()
            # (23-nov) Solo si de verdad parece un nombre (_nombre_promo): antes tomaba la primera palabra y le quitaba
            # los números, y «15millones» quedaba como «Millones», «pero cuánto…» como «Pero», «soy de Cali» como «De».
            for pat in ('me llamo ', 'mi nombre es ', 'soy '):
                if pat in low:
                    rest = txt[low.index(pat) + len(pat):].strip()
                    if pat == 'soy ' and re.match(r'(de|del|la|el|una?|muy|madre|mama|mamá)\b', rest, re.I):
                        continue
                    r = _nombre_promo(re.split(r'[,.;\n]| y ', rest)[0])
                    if r:
                        return r[0]
            if i > 0 and history[i-1].get('role') == 'assistant':
                bot = (history[i-1].get('content') or '').lower()
                if ('nombre' in bot or 'cómo te llamas' in bot or 'como te llamas' in bot):
                    r = _nombre_promo(txt)
                    if r:
                        return r[0]
        # 3. sender_name como último recurso
        nm = (sender_name or '').strip()
        # Si tiene chars no-alfanuméricos adjacentes (emojis, símbolos), filtrarlos
        has_non_letter_symbol = any(not (ch.isalnum() or ch.isspace()) for ch in nm)
        if has_non_letter_symbol:
            return ''  # 💕TEST💕, 💕 ASHLY 💕 → no confiable
        # (23-nov) Solo si el perfil parece nombre real («Laura Gómez»), no «M E LI SA», «Mafe» de 1 letra ni usuarios
        r = _nombre_promo(nm)
        if r and all(len(w) >= 2 for w in r[0].split()):
            return r[0]
        return ''

    def _validate_notify_fields(self, fields, history, sender_name, sender_id):
        """Limpia campos críticos del NOTIFY in-place. Aplica fallbacks
        desde el historial cuando el modelo dejó '.', 'desconocida',
        'sin nombre', '—', vacío, etc."""
        # nombre
        nombre = (fields.get('nombre') or '').strip()
        bad_name = (not nombre or
                    not any(c.isalpha() for c in nombre) or
                    nombre.lower() in ('.', '—', '-', 'sin nombre', 'no especificado') or
                    not _nombre_promo(nombre))   # (23-nov) «😍Mi Vida😍», «Millones», usuarios… no son nombres
        if bad_name:
            recovered = self._extract_name_from_history(history, sender_name)
            fields['nombre'] = recovered or 'Paciente'
            print(f"[CX] NOTIFY nombre rescued: {nombre!r} → {fields['nombre']!r}", flush=True)
        # ciudad
        ciudad = (fields.get('ciudad') or '').strip().lower()
        bad_city = (not ciudad or
                    ciudad in ('desconocida', '—', '-', 'no especificada', 'no especificado'))
        if bad_city:
            recovered = self._ciudad_from_history(history)
            if recovered:
                fields['ciudad'] = recovered
                print(f"[CX] NOTIFY ciudad rescued: → {recovered!r}", flush=True)
            else:
                fields['ciudad'] = 'desconocida'
        # procedimiento — fallback suave (no inventar)
        proc = (fields.get('procedimiento') or '').strip().lower()
        if not proc or proc in ('—', '-', 'no especificado', 'desconocido'):
            fields['procedimiento'] = fields.get('procedimiento') or 'consulta general'
        return fields

    @staticmethod
    def _es_eleccion_valoracion(msgs):
        """True si en la conversación el paciente está eligiendo una
        valoración con Dr. Gio (opciones 1/2 con precio) en lugar del
        prediagnóstico gratuito. Si True → bloquear check_slots_cx.

        Escanea TODA la conversación (no solo el último turno) para
        que el bloqueo persista aunque el paciente envíe mensajes
        posteriores como un correo, "ok", "gracias", etc.
        """
        all_user_parts = []
        all_bot_parts = []
        for m in msgs:
            c = m.get('content', '')
            text = ''
            if isinstance(c, str):
                text = c
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get('type') == 'text':
                        text += b.get('text', '')
            if not text:
                continue
            if m.get('role') == 'user':
                all_user_parts.append(text)
            elif m.get('role') == 'assistant':
                all_bot_parts.append(text)
        all_user = ' '.join(all_user_parts).lower()
        all_bot = ' '.join(all_bot_parts).lower()

        # 1) Confirmaciones del bot en CUALQUIER mensaje anterior:
        bot_confirm = [
            'vamos con la valoración presencial',
            'vamos con la valoracion presencial',
            'vamos con la valoración virtual',
            'vamos con la valoracion virtual',
            'valoración presencial con el dr',
            'valoracion presencial con el dr',
            'valoración virtual con el dr',
            'valoracion virtual con el dr',
            'coordinará tu valoración',
            'coordinara tu valoracion',
            'coordinar tu valoración con el dr',
            'coordinar tu valoracion con el dr',
        ]
        if any(s in all_bot for s in bot_confirm):
            return True

        # 2) Señales directas del paciente en CUALQUIER mensaje:
        direct_user = [
            'valoracion virtual', 'valoración virtual',
            'valoracion presencial', 'valoración presencial',
            'presencial con dr', 'virtual con dr',
            '$160', '$250', '$260', '160.000', '250.000', '260.000',
        ]
        if any(s in all_user for s in direct_user):
            return True

        # 3) Si el ÚLTIMO mensaje del paciente fue un número en respuesta
        # a una OFERTA del bot (el mensaje del bot inmediato anterior).
        last_user = ''
        last_bot = ''
        for m in reversed(msgs):
            c = m.get('content', '')
            text = ''
            if isinstance(c, str):
                text = c
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get('type') == 'text':
                        text += b.get('text', '')
            if not text:
                continue
            if m.get('role') == 'user' and not last_user:
                last_user = text
            elif m.get('role') == 'assistant' and not last_bot:
                last_bot = text
            if last_user and last_bot:
                break
        u = (last_user or '').lower()
        b = (last_bot or '').lower()
        num = u.strip().rstrip('.!,').replace('️⃣', '').strip()
        if num in {'1', '2', '3', 'uno', 'dos', 'tres',
                   '1️⃣', '2️⃣', '3️⃣'}:
            num_norm = num.replace('1️⃣', '1').replace('2️⃣', '2').replace('3️⃣', '3')
            if not b:
                return False
            if '1️⃣ valoración' in b or '1️⃣ valoracion' in b:
                return num_norm in {'1', '2', 'uno', 'dos'}
            if '1️⃣ prediagn' in b:
                return num_norm in {'2', '3', 'dos', 'tres'}
        return False

    @staticmethod
    def _turno_canal(opcion):
        """Determina qué fila de asesoras_turno usar según la opción elegida.
        FUSIÓN: valoración (opción 1/2) y leads calientes comparten el MISMO
        sistema de turno → canal 'cirugia'. El prediagnóstico tiene su propio
        canal 'cirugia_prediag' (no pasa por aquí).
        """
        opcion_str = str(opcion or '').lower()
        if any(k in opcion_str for k in ('1', 'virtual', '2', 'presencial', 'valoracion', 'valoración')):
            # Solo si NO menciona 'prediagnóstico' / 'gratuito'
            if not any(k in opcion_str for k in ('3', 'prediag', 'gratuito')):
                return 'cirugia'
        return 'cirugia'

    def _try_bypass_valoracion_cx(self, history, text, sender_id,
                                  sender_name, canal, send):
        """Si la conversación indica que el paciente eligió valoración
        con Dr. Gio (opción 1/2 con precio en CALIENTE/URGENTE o 2/3
        en TIBIO), Python genera cierre + NOTIFY tipo=valoracion sin
        invocar Claude. Retorna user_facing (str) si bypass aplicó,
        None si no aplica."""
        if not self._es_eleccion_valoracion(history):
            return None

        # Dedup: si ya hay un mensaje saliente previo con NOTIFY
        # tipo=valoracion en el historial, no volver a notificar.
        for m in reversed(history[:-1]):
            if m.get('role') == 'assistant':
                c = m.get('content')
                txt = c if isinstance(c, str) else ''
                if ('<<<NOTIFY>>>' in txt and
                        ('tipo: valoracion' in txt.lower() or
                         'tipo:valoracion' in txt.lower())):
                    return None  # ya notificado en este flujo

        # FIX 1 — Dedup unificado: cualquier NOTIFY (cualquier tipo) en <24h.
        if self._already_notified_cx(sender_id, canal):
            print("[CX] bypass valoracion — ya notificado <24h, no re-notificar", flush=True)
            return None
        # FIX 2 (regla C) — si el lead ya tiene asesora asignada, no re-notificar.
        _lead_byp = self._check_lead_crm(sender_id)
        if _lead_byp and (_lead_byp.get('asesora_asignada') or '').strip():
            print("[CX] bypass valoracion — lead ya tiene asesora, no re-notificar", flush=True)
            return None

        # Detectar opción específica del último mensaje del paciente
        u = (text or '').strip().lower()
        if 'presencial' in u or '260' in u:
            opcion_label = 'Valoración presencial $250.000'
        elif 'virtual' in u or '160' in u:
            opcion_label = 'Valoración virtual $160.000'
        else:
            opcion_label = 'Valoración con Dr. Gio'

        # Extraer nombre, ciudad, procedimiento del historial.
        hist_text = ' '.join(
            m.get('content', '') if isinstance(m.get('content'), str) else ''
            for m in history)
        nombre = self._extract_name_from_history(history, sender_name)

        # Ciudad: primera mención cronológica con contexto ('vivo en',
        # 'soy de', etc.) > primera mención simple. Evita el bug del
        # keyword-match por orden de lista (que devolvía 'barranquilla'
        # aunque el paciente dijera 'vivo en Medellín').
        ciudad = self._ciudad_from_history(history)

        # Procedimiento: buscar términos quirúrgicos en primer mensaje
        # del paciente que mencione uno (orden cronológico).
        procedimiento = ''
        for m in history:
            if m.get('role') != 'user':
                continue
            txt = (m.get('content') or '').lower()
            for proc in ('mommy makeover', 'mommy', 'paquete mama',
                         'paquete embarazo', 'perdida de peso cirugia',
                         'exceso de piel',
                         'lipoescultura 360', 'lipoescultura', 'lipo',
                         'mamoplastia', 'abdominoplastia', 'blefaroplastia',
                         'rinoplastia', 'lifting', 'papada',
                         'ginecomastia', 'otoplastia',
                         'bbl', 'gluteos', 'lipotransferencia'):
                if proc in txt:
                    procedimiento = proc.title()
                    break
            if procedimiento:
                break

        saludo = f"¡Perfecto {nombre}! 💙" if nombre else "¡Perfecto! 💙"
        cierre = (
            f"{saludo}\n"
            "En breve nuestra coordinadora de\n"
            "cirugía plástica te contactará para coordinar\n"
            "tu valoración con el Dr. Gio.\n"
            "La Belleza 440 ✨"
        )
        notify_block = (
            "<<<NOTIFY>>>\n"
            f"nombre: {nombre or 'sin nombre'}\n"
            f"telefono: {sender_id}\n"
            f"canal: {canal}\n"
            f"ciudad: {ciudad or 'desconocida'}\n"
            f"procedimiento: {procedimiento or 'consulta general'}\n"
            "score: CALIENTE\n"
            "tipo: valoracion\n"
            f"opcion_elegida: {opcion_label}\n"
            "accion: Contactar HOY para coordinar valoración con Dr. Gio\n"
            "prioridad: CALIENTE\n"
            "<<<END>>>"
        )
        full_response = cierre + "\n\n" + notify_block

        # Strip → user_facing.
        user_facing = re.sub(r'<<<NOTIFY>>>.*?<<<END>>>', '',
                             full_response, flags=re.DOTALL).strip()
        user_facing = re.sub(r'\n{3,}', '\n\n', user_facing).strip()

        # Enviar (si send=True) y guardar.
        if user_facing and send:
            client = self.instagram if canal.startswith('instagram') else self.whapi
            r = client.send_text(sender_id, user_facing)
            print(f"[CX] bypass valoracion send_text result={r}", flush=True)
        if user_facing:
            self._save_message(sender_id, sender_name, full_response,
                               'saliente', 'bot', canal=canal)

        # Notificar al staff (Sara/Sharon/Central/Dr. Gio según _turno_canal).
        notify_data = notify_block.split('<<<NOTIFY>>>', 1)[1] \
                                   .split('<<<END>>>', 1)[0].strip()
        fields = self._parse_notify(notify_data)
        self._notify_lead(fields, sender_id, canal=canal)

        return user_facing

    def _push_core440_lead(self, nombre, asesora_slug, canal_crm, *,
                           temperatura='', procedimiento='', ciudad='',
                           fecha_disponible='', tipo_atencion='', telefono=''):
        """Notificación push a CORE440 con toda la info del lead (best-effort)."""
        try:
            import urllib.request as _u, json as _j
            label = ASESORA_LABEL.get(asesora_slug, (asesora_slug or '').capitalize()) if asesora_slug else '—'
            payload = _j.dumps({
                'tipo': 'nuevo_lead', 'paciente_nombre': nombre, 'asesora': label,
                'canal': 'Instagram' if canal_crm == 'instagram' else 'WhatsApp', 'linea': 'quirurgico',
                'temperatura': (temperatura or '').lower(),
                'procedimiento': procedimiento or '',
                'ciudad': ciudad or '',
                'fecha_disponible': fecha_disponible or '',
                'tipo_atencion': tipo_atencion or '',
                'telefono': telefono or '',
            }).encode()
            req = _u.Request('https://core440-440clinic.vercel.app/api/push/notify',
                             data=payload, headers={'Content-Type': 'application/json'}, method='POST')
            _u.urlopen(req, timeout=6)
        except Exception as e:
            print(f"[CX] push core440 lead error: {e}", flush=True)

    # ------------------------------------------------------------------
    # MedFiles — destino de leads + pausa cuando un humano toma la conversación
    # ------------------------------------------------------------------
    @staticmethod
    def _medfiles_cfg():
        """(base_url, clave). clave vacía → integración desactivada."""
        base = (os.environ.get('MEDFILES_URL') or _MEDFILES_DEFAULT_URL).strip().rstrip('/')
        clave = (os.environ.get('MEDFILES_BOT_CLAVE') or '').strip()
        return base, clave

    @staticmethod
    def _es_canal_instagram(canal):
        return 'instagram' in (canal or '').lower()

    @staticmethod
    def _tel_valido(tel):
        """Dígitos de un teléfono plausible (7–15 dígitos) o ''."""
        d = re.sub(r'[^\d]', '', str(tel or ''))
        return d if 7 <= len(d) <= 15 else ''

    def _con_coordinadora(self, texto):
        """«nuestra coordinadora de cirugía plástica» → «tu coordinadora de cirugía plástica Amalfi» cuando ya tiene una asignada."""
        n = (getattr(self, '_coord_nombre', '') or '').strip()
        if not n or not texto:
            return texto
        t = re.sub(r'\bUna de nuestras coordinadoras de cirug[ií]a pl[aá]stica\b', f'{n}, tu coordinadora de cirugía plástica,', texto)
        t = re.sub(r'\buna de nuestras coordinadoras de cirug[ií]a pl[aá]stica\b', f'{n}, tu coordinadora de cirugía plástica,', t)
        t = re.sub(r'\bNuestra coordinadora de cirug[ií]a pl[aá]stica\b', f'Tu coordinadora de cirugía plástica {n}', t)
        t = re.sub(r'\bnuestra coordinadora de cirug[ií]a pl[aá]stica\b', f'tu coordinadora de cirugía plástica {n}', t)
        t = re.sub(r'\b[Oo]ur patient coordinator\b', f'{n}, your patient coordinator,', t)
        return t

    def _medfiles_pausado(self, telefono):
        """GET /api/entrada/bot?telefono=… → True si alguien del equipo ya
        escribió desde MedFiles (el bot se calla). Fail-open: cualquier error,
        timeout o config faltante → False."""
        self._coord_nombre = ''
        self._apoyo = False
        self._conocida = False
        self._nombre_mf = ''
        self._hist_mf = []
        base, clave = self._medfiles_cfg()
        tel = self._tel_valido(telefono)
        if not clave or not tel:
            return False
        try:
            url = f"{base}/api/entrada/bot?telefono={urllib.parse.quote(tel)}"
            req = urllib.request.Request(url, headers={
                'X-Clave': clave, 'Accept': 'application/json',
                'User-Agent': _BROWSER_UA}, method='GET')
            with urllib.request.urlopen(req, timeout=3) as r:
                data = json.loads(r.read() or b'{}')
            pausado = bool((data or {}).get('pausado'))
            self._coord_nombre = ((data or {}).get('coordinadora') or '').strip()   # 4-dic: el bot la nombra
            self._apoyo = bool((data or {}).get('apoyo'))   # 4-dic: el equipo ya la atendió → modo apoyo
            # 8-dic: paciente conocida (asesoría, cotización o ya operada) → también modo apoyo, con su nombre y lo hablado
            self._conocida = bool((data or {}).get('conocida'))
            self._nombre_mf = ((data or {}).get('nombre') or '').strip()
            self._hist_mf = (data or {}).get('historial') or []
            print(f"[CX] medfiles pausado={pausado} tel={tel}", flush=True)
            return pausado
        except Exception as e:
            print(f"[CX] medfiles pausado check err (fail-open): {e}", flush=True)
            return False

    @staticmethod
    def _resumen_conversacion(history, ultimo_bot='', n=20):
        """Mensajes de la paciente (últimos ~n) como lista
        (sin bloques NOTIFY/SLOTS ni el prefijo [tel|nombre])."""
        lineas = []
        msgs = list(history or [])
        if ultimo_bot:
            msgs.append({'role': 'assistant', 'content': ultimo_bot})
        for m in msgs[-n:]:
            c = m.get('content')
            if not isinstance(c, str):
                continue
            c = re.sub(r'<<<NOTIFY>>>.*?<<<END>>>', '', c, flags=re.DOTALL)
            c = re.sub(r'<<<SLOTS>>>.*?<<<END_SLOTS>>>', '', c, flags=re.DOTALL)
            c = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', c.strip())
            c = c.strip()
            if not c:
                continue
            # Solo lo que escribió la paciente: los mensajes del bot son fijos y largos (la asesora ya los conoce)
            if m.get('role') == 'assistant':
                continue
            lineas.append(f"• {c}")
        return ('Lo que escribió la paciente:\n' + '\n'.join(lineas))[-3900:] if lineas else ''

    @staticmethod
    def _pauta_from_history(history, text=''):
        """Pauta según el PRIMER mensaje del paciente (el texto prellenado del
        anuncio). Solo el primero, para no confundir p. ej. 'turismo todo
        incluido' dicho más adelante."""
        primero = next((m.get('content') for m in (history or [])
                        if m.get('role') == 'user' and isinstance(m.get('content'), str)),
                       text or '')
        low = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', primero or ''))
        if _promo_activa() and any(k in low for k in _PAUTA_MAMO_KW):
            return _PAUTA_MAMO_LABEL
        # Pauta internacional (desde 21-nov-2026): "¡Hola! me interesa operarme en colombia"
        if any(k in low for k in _INTER_KW):
            return 'Pauta internacional'
        return None

    def _medfiles_idioma(self, telefono, idioma):
        """Avisa a MedFiles el idioma de la persona (etiqueta EN en el pipeline). Si falla, no pasa nada."""
        base, clave = self._medfiles_cfg()
        if not clave:
            return
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot", method='POST',
                                         data=json.dumps({'accion': 'idioma', 'telefono': telefono, 'idioma': idioma}).encode(),
                                         headers={'Content-Type': 'application/json', 'X-Clave': clave, 'User-Agent': 'BOT440/1.0'})
            with urllib.request.urlopen(req, timeout=6) as r:
                print(f"[CX] medfiles idioma={idioma} → {r.read()[:80]!r}", flush=True)
        except Exception as e:
            print(f"[CX] medfiles idioma error: {e}", flush=True)

    _RE_CEL = re.compile(r'(?<!\d)(?:\+?\s?57[\s.-]?)?(3\d{2})[\s.-]?(\d{3})[\s.-]?(\d{4})(?!\d)')
    _RE_INTL = re.compile(r'\+\s?(\d[\d\s.-]{8,17}\d)')

    def _numero_lid(self, history, text=''):
        """Número real de quien escribe con número oculto (LID): el que WhatsApp ya compartió (WHAPI)
        o el que la persona escribió en el chat. '' si aún no se sabe."""
        if not getattr(self, '_es_lid', False):
            return ''
        if getattr(self, '_tel_lid', None) is None:
            tel = self.whapi.numero_de_lid(self._chat_id) if self._chat_id else ''
            if not tel:
                textos = [m.get('content') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)] + [text or '']
                for t in reversed(textos):
                    t = re.sub(r'^\[[^\]]*\]:\s*', '', t)   # quita el prefijo [código|nombre]:
                    m = self._RE_CEL.search(t)
                    if m:
                        tel = '57' + ''.join(m.groups()); break
                    m = self._RE_INTL.search(t)
                    if m:
                        tel = re.sub(r'\D', '', m.group(1)); break
            self._tel_lid = tel or ''
        return self._tel_lid

    def _nombre_escrito_ok(self, nombre, history, text='', ciudad=''):
        """El nombre es real y lo escribió la persona en el chat (no el del perfil, ni un emoji, ni la ciudad)."""
        nom = (nombre or '').strip()
        if not nom or not _nombre_promo(nom):
            return False
        primera = _sin_tildes(nom.split()[0]).lower()
        if primera in ('paciente', 'cliente', 'usuario', 'sin'):
            return False
        _n = _sin_tildes(nom).lower().strip(' .,')
        _ciudades = [c for c in (ciudad, self._ciudad_from_history((history or []) + [{'role': 'user', 'content': text or ''}])) if c]
        if any(_n == _sin_tildes(str(c)).lower().strip(' .,') or _n == _sin_tildes(str(c)).lower().split(',')[0].strip()
               for c in _ciudades):
            return False
        escrito = _sin_tildes(' '.join([m.get('content') or '' for m in (history or [])
                                        if m.get('role') == 'user' and isinstance(m.get('content'), str)] + [text or ''])).lower()
        return bool(re.search(r'\b' + re.escape(primera) + r'\b', escrito))

    def _datos_faltantes(self, f, history, text=''):
        """Datos obligatorios que faltan para crear el lead: ciudad, y celular si WhatsApp lo ocultó.
        (El nombre sale del perfil de WhatsApp; el correo se pide pero no es obligatorio.)"""
        faltan = []
        # (24-nov, Dr.) Sin nombre real que la persona haya ESCRITO no hay lead: se le pide (no vale el del perfil de
        # WhatsApp, un emoji, «Paciente», ni la ciudad tomada como nombre: «¡Listo, Cali!»)
        if not self._nombre_escrito_ok(f.get('nombre'), history, text, f.get('ciudad')):
            faltan.append('nombre')
        # (6-dic, Dr.) La ciudad ya NO es obligatoria: nombre + interés en la cirugía = lead (la coordinadora la pregunta)
        if getattr(self, '_es_lid', False):
            tf = self._tel_valido(f.get('telefono'))
            if not self._numero_lid(history, text) and not (tf and len(tf) <= 13):
                faltan.append('celular')
        elif getattr(self, '_canal_ig', False):
            # Instagram no trae el número: sin celular la asesora no puede escribirle por WhatsApp
            tf = self._tel_valido(f.get('telefono'))
            if not self._tel_escrito(history, text) and not (tf and len(tf) <= 13):
                faltan.append('celular')
        return faltan

    def _tel_escrito(self, history, text=''):
        """Número de celular que la persona escribió en el chat ('' si no hay)."""
        textos = [m.get('content') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)] + [text or '']
        for t in reversed(textos):
            t = re.sub(r'^\[[^\]]*\]:\s*', '', t)
            m = self._RE_CEL.search(t)
            if m:
                return '57' + ''.join(m.groups())
            m = self._RE_INTL.search(t)
            if m:
                return re.sub(r'\D', '', m.group(1))
        return ''

    @staticmethod
    def _texto_reciente(history, text, n=4):
        """Lo que la paciente escribió hace poco (este mensaje + sus últimos n), para afinar las fotos."""
        prev = [m.get('content') for m in (history or [])[-2 * n:] if m.get('role') == 'user' and isinstance(m.get('content'), str)]
        return ' · '.join(prev[-n:] + [text or ''])

    def _fotos_resultados(self, clave, maximo=2, texto=''):
        """Fotos de resultados de MedFiles para ese procedimiento: [(titulo, enlace)]. [] si no hay o falla.
        (14-dic, caso Kamila) Pexia: si pidió SIN implantes, solo fotos de pexia sin implantes; si pidió CON, solo con."""
        patron = FOTO_PATRON.get(clave or '')
        if clave == 'pexia' and texto:
            if re.search(r'(?i)\bsin\s+(\w+\s+)?(implante|pr[oó]tesis|silicona)', texto):
                patron = r'^\s*pexia.*sin implantes'
            elif re.search(r'(?i)\bcon\s+(\w+\s+)?(implante|pr[oó]tesis|silicona)', texto):
                patron = r'^\s*pexia.*con implantes'
        _, clave_mf = self._medfiles_cfg()
        if not patron or not clave_mf or not self.sb_url:
            return []
        try:
            req = urllib.request.Request(
                f"{self.sb_url}/rest/v1/rpc/bot_fotos_resultados",
                data=json.dumps({'p_clave': clave_mf, 'p_patron': patron, 'p_max': maximo}).encode(),
                headers={'apikey': self.sb_key, 'Authorization': f'Bearer {self.sb_key}',
                         'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(req, timeout=6) as r:
                filas = json.loads(r.read() or b'[]')
            return [(f.get('titulo') or '', f.get('enlace') or '') for f in filas if f.get('enlace')]
        except Exception as e:
            print(f"[CX] fotos resultados err: {e}", flush=True)
            return []

    def _mensaje_faltan(self, f, faltan, interes, history):
        """Pide en un mensaje corto solo lo que falta (una sola vez)."""
        nom = ((f.get('nombre') or '').strip().split() or [''])[0].capitalize()
        if nom.lower() in ('paciente', 'sin', '') or 'nombre' in faltan:
            nom = ''
        mod = (f.get('modalidad') or '').strip().lower()
        que = ('tu *asesoría virtual gratuita*' if interes.startswith('asesor')
               else f"tu *valoración {mod + ' ' if mod in ('presencial', 'virtual') else ''}con el Dr. Gio*")
        proc = (f.get('procedimiento') or '').strip().replace('_', ' ')
        if proc.lower() in ('consulta general', 'no especificado', '-', ''):
            proc = ''
        _pp_f = _promo_de_historial(history) if _promo_activa() else None
        if _pp_f is not None:
            # Promo 10 cupos: no se ofrece asesoría; la asesora la llama para revisar si califica
            lineas = [f"¡Perfecto{', ' + nom if nom else ''}! 💙 Ya tengo tu solicitud para los *10 cupos*"
                      + (f" de tu *{_pp_f.lower()}*" if _pp_f else '') + " ✅",
                      "", "Para que nuestra coordinadora de cirugía plástica te llame y revise si calificas, solo me falta:"]
        else:
            lineas = [f"¡Perfecto{', ' + nom if nom else ''}! 💙 Ya tengo {que}" + (f" de *{proc}*" if proc else '') + " ✅",
                      "", "Para que nuestra coordinadora de cirugía plástica te agende solo me falta:"]
        if 'nombre' in faltan:
            lineas.append("👤 Tu *nombre completo*")
        if 'ciudad' in faltan:
            lineas.append("📍 ¿En qué *ciudad* vives?")
        if 'celular' in faltan:
            lineas.append("📱 Tu número de *celular*")
        return '\n'.join(lineas)

    def crear_leads_pendientes(self, minutos=30):
        """Cada 10 min (cron): quien pidió agendar y no terminó de dar sus datos en `minutos` → se crea el lead
        con lo que haya, marcado ⚠️ datos incompletos, y se avisa a la asesora. Así nadie se pierde."""
        if not self.sb_url or not self.sb_key:
            return []
        ahora = _dt.now(_tz.utc)
        desde, hasta = (ahora - _td(hours=24)).isoformat(), (ahora - _td(minutes=minutos)).isoformat()
        params = (f"canal=eq.cirugia&direccion=eq.saliente"
                  f"&or=(mensaje.ilike.*PENDIENTE*,mensaje.ilike.*Nombre%20completo*)"
                  f"&created_at=gte.{urllib.parse.quote(desde)}&created_at=lte.{urllib.parse.quote(hasta)}"
                  f"&select=contacto_telefono,contacto_nombre,mensaje,created_at&order=created_at.desc&limit=200")
        try:
            req = urllib.request.Request(f"{self.sb_url}/rest/v1/conversaciones_440?{params}", headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=10) as r:
                filas = json.loads(r.read()) or []
        except Exception as e:
            print(f"[CX-PEND] consulta err: {e}", flush=True)
            return []
        hechos, vistos = [], set()
        for fila in filas:
            tel = str(fila.get('contacto_telefono') or '')
            if not tel or tel in vistos:
                continue
            vistos.add(tel)
            try:
                hist = self._load_history(tel, canal='cirugia')
                # Solo si después del pedido no hubo lead y la conversación lleva quieta `minutos`
                ult_bot = [m.get('content') or '' for m in hist if m.get('role') == 'assistant']
                idx = max((i for i, c in enumerate(ult_bot) if '<<<PENDIENTE>>>' in c or 'Nombre completo' in c), default=-1)
                if idx < 0 or any('<<<NOTIFY>>>' in c for c in ult_bot[idx:]) or self._already_notified_cx(tel, 'cirugia'):
                    continue
                if not self._quieta(tel, minutos):
                    continue   # sigue conversando
                # Si una asesora ya le escribe desde MedFiles, igual se crea el lead (antes se saltaba y no quedaba
                # en el CRM; 23-nov): MedFiles se lo asigna a la asesora que tiene el chat.
                pedido = ult_bot[idx]
                # contacto_telefono ya puede traer el "@lid" (chat_id completo): no se le agrega otra vez
                self._chat_id = (tel if tel.endswith('@lid') else tel + '@lid') if len(re.sub(r'\D', '', tel)) > 13 else ''
                self._es_lid, self._tel_lid, self._idioma = bool(self._chat_id), None, 'es'
                pend = re.search(r'<<<PENDIENTE>>>(.*?)<<<END_PENDIENTE>>>', pedido, re.S)
                if pend:
                    fields = self._parse_notify(pend.group(1)) or {}
                else:
                    fields = self._campos_desde_pedido(hist, pedido, fila.get('contacto_nombre') or '')
                self._validate_notify_fields(fields, hist, fila.get('contacto_nombre') or '', tel)
                # (24-nov, Dr.) Sin nombre real NO hay lead: si no lo dio (o es el del perfil de WhatsApp / un emoji),
                # no se crea. Queda en el reporte diario de las 7 am como «a medias» y el Dr. decide si se le rescata.
                if not self._nombre_escrito_ok(fields.get('nombre'), hist, '', fields.get('ciudad')):
                    print(f"[CX-PEND] {tel[-4:]} sin nombre real — no se crea lead", flush=True)
                    continue
                falt = self._datos_faltantes(fields, hist)
                fields['incompleto'] = ', '.join(falt) if falt else 'no terminó de responder el pedido de datos'
                self._ultimo_lead_ok = None
                res = self._notify_lead(fields, tel, canal='cirugia', history=hist, ultimo_bot=pedido)
                if self._ultimo_lead_ok is False:
                    # MedFiles no lo creó: sin la nota, el próximo cron (o el siguiente mensaje de la persona) lo reintenta
                    print(f"[CX-PEND] {tel[-4:]} MedFiles no creó el lead — se reintenta", flush=True)
                    continue
                bloque = '\n'.join(f"{k}: {v}" for k, v in fields.items() if k != 'incompleto')
                # Nota interna en el historial del bot (la persona no la ve): evita crear el lead dos veces
                self._save_message(tel, fila.get('contacto_nombre') or None,
                                   '(Nota interna: lead creado automáticamente porque no terminó de dar sus datos)\n\n<<<NOTIFY>>>\n' + bloque + '\n<<<END>>>',
                                   'saliente', 'bot', canal='cirugia')
                hechos.append({'telefono': tel[-4:], 'resultado': str(res)[:40], 'falta': fields['incompleto']})
                print(f"[CX-PEND] lead creado {tel[-4:]} falta={fields['incompleto']}", flush=True)
            except Exception as e:
                print(f"[CX-PEND] {tel[-4:]} err: {e}", flush=True)
        return hechos

    _RE_NOMBRE = re.compile(r'^\s*[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+(\s+[A-ZÁÉÍÓÚÑa-záéíóúñ][a-záéíóúñ]+){1,3}\s*[.,]?\s*$')

    def _trae_datos(self, text):
        """¿El mensaje trae algún dato de los que se pidieron? (nombre, ciudad, correo, número o presencial/virtual).
        Una aclaración como "no quiero implantes, quiero la reducción" no cuenta."""
        t = re.sub(r'^\[[^\]]*\]:\s*', '', text or '')
        if re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', t) or self._RE_CEL.search(t) or self._RE_INTL.search(t):
            return True
        if re.search(r'\b(presencial|virtual)\b', t, re.I) and len(t) < 120:
            return True
        if self._ciudad_from_history([{'role': 'user', 'content': t}]):
            return True
        return any(self._RE_NOMBRE.match(l) and not re.search(r'\b(quiero|tengo|hola|gracias|buen[oa]s?|cirug|lipo|abdomen|senos)\b', l, re.I)
                   for l in t.split('\n'))

    @staticmethod
    def _interes_elegido(hist, pedido):
        """Qué quiere: lo dice el pedido de datos; si era el de "escoge 1 o 2", lo que respondió después."""
        if 'Dime cuál prefieres' not in (pedido or ''):
            return 'valoracion' if re.search(r'agendar tu \*valoraci', pedido or '', re.I) else 'asesoria'
        ult = ' '.join(m.get('content') or '' for m in (hist or [])[-6:] if m.get('role') == 'user')
        ult = re.sub(r'\[[^\]]*\]:', ' ', ult)
        if re.search(r'asesor|gratis|gratuita|\b1\b|1️⃣|la primera', ult, re.I):
            return 'asesoria'
        if re.search(r'valoraci|consulta|doctor|\bdr\b|presencial|virtual|\b2\b|2️⃣|la segunda', ult, re.I) or re.search(VIDEO_DOCTOR, ult, re.I):
            return 'valoracion'
        return 'asesoria'

    def _campos_desde_pedido(self, hist, pedido, nombre_perfil=''):
        """Lo que ya se sabe para el lead cuando se le pidieron los datos: qué quiere (por el pedido), modalidad,
        procedimiento y nombre (lo que escribió o su perfil). Ciudad, correo y número los completa _validate/_notify."""
        from core.pasos_cx import _procedimiento_conversado
        dicho = ' '.join(m.get('content') or '' for m in (hist or []) if m.get('role') == 'user')
        return {
            'nombre': self._extract_name_from_history(hist, nombre_perfil) or '',   # (23-nov) sin el perfil crudo («😍Mi Vida😍»)
            'interes': self._interes_elegido(hist, pedido),
            'modalidad': 'virtual' if (re.search(r'\bvirtual\b', dicho, re.I) and not re.search(r'asesor[ií]a virtual', dicho, re.I))
                         or re.search(VIDEO_DOCTOR, dicho, re.I) else 'presencial' if re.search(r'\bpresencial\b', dicho, re.I) else '',
            'procedimiento': _procedimiento_conversado(hist) or '',
        }

    def _quieta(self, tel, minutos):
        """True si la persona y el bot no se han escrito en los últimos `minutos`."""
        desde = (_dt.now(_tz.utc) - _td(minutes=minutos)).isoformat()
        params = (f"contacto_telefono=eq.{urllib.parse.quote(tel)}&canal=eq.cirugia"
                  f"&created_at=gte.{urllib.parse.quote(desde)}&select=created_at&limit=1")
        try:
            req = urllib.request.Request(f"{self.sb_url}/rest/v1/conversaciones_440?{params}", headers=self._sb_headers(), method='GET')
            with urllib.request.urlopen(req, timeout=6) as r:
                return not json.loads(r.read())
        except Exception:
            return False

    def _cambio_opcion(self, sender_id, history, text, canal):
        """Ya dejó sus datos y ahora escoge otra opción (ej. de asesoría a valoración presencial):
        se actualiza el lead en MedFiles y se le avisa a la asesora."""
        from core.pasos_cx import _datos_lead, eleccion_post
        nombre, interes, modalidad = _datos_lead(history)
        nuevo, mod = eleccion_post(text, interes)
        if nuevo[:5] == interes[:5] and (not mod or mod == modalidad):
            return
        base, clave = self._medfiles_cfg()
        if not clave or self._es_canal_instagram(canal):
            return
        que = 'asesoría virtual gratuita' if nuevo.startswith('asesor') else f"valoración con el Dr.{' (' + mod + ')' if mod else ''}"
        _limpio = re.sub(r'^\[[^\]]*\]:\s*', '', text or '')
        body = {'accion': 'completar', 'canal': 'whatsapp', 'chat_id': getattr(self, '_chat_id', '') or None, 'telefono_chat': str(sender_id),
                'interes': nuevo, 'modalidad': mod or None, 'nota': 'Escribió: "' + _limpio[:150] + '"'}
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot", data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json',
                                                  'User-Agent': _BROWSER_UA}, method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read() or b'{}')
        except Exception as e:
            print(f"[CX] cambio de opción err: {e}", flush=True)
            return
        asesora_tel = re.sub(r'[^\d]', '', str(((data.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if asesora_tel:
            base_mf, _ = self._medfiles_cfg()
            link = f"{base_mf}/crm/whatsapp?persona={data['persona']}" if data.get('persona') else f"{base_mf}/crm"
            self._avisar_asesora_y_dr(asesora_tel, data.get('copias'), f"🔄 *{data.get('nombre') or nombre or 'Paciente'}* ahora prefiere *{que}*\nAtiéndelo desde MedFiles 👉 {link}", 'aviso cambio')

    def _completar_lead(self, sender_id, history, text, canal):
        """Lo que la persona escribe DESPUÉS de crearse su lead (ciudad, correo, número real) se agrega en MedFiles.
        Si llega su número (estaba oculto) se le avisa a la asesora."""
        if self._es_canal_instagram(canal):
            return
        _limpio = re.sub(r'^\[[^\]]*\]:\s*', '', text or '')
        email = re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', _limpio)
        tel = self._numero_lid(history, text) if getattr(self, '_es_lid', False) and (self._RE_CEL.search(_limpio) or self._RE_INTL.search(_limpio)) else ''
        ciudad = self._ciudad_from_history([{'role': 'user', 'content': _limpio}])
        if not (email or tel or ciudad):
            return
        base, clave = self._medfiles_cfg()
        if not clave:
            return
        body = {'accion': 'completar', 'canal': 'whatsapp', 'chat_id': self._chat_id or None, 'telefono_chat': str(sender_id),
                'telefono': tel or None, 'email': email.group(0) if email else None, 'ciudad': ciudad or None}
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot", data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json',
                                                  'User-Agent': _BROWSER_UA}, method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read() or b'{}')
        except Exception as e:
            print(f"[CX] completar lead err: {e}", flush=True)
            return
        cambios = data.get('cambios') or []
        print(f"[CX] completar lead → {cambios}", flush=True)
        asesora_tel = re.sub(r'[^\d]', '', str(((data.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if tel and any(c.startswith('celular') for c in cambios) and asesora_tel:
            base_mf, _ = self._medfiles_cfg()
            link = f"{base_mf}/crm/whatsapp?persona={data['persona']}" if data.get('persona') else f"{base_mf}/crm"
            self._avisar_asesora_y_dr(asesora_tel, data.get('copias'), "\n".join([
                "📱 *Ya tenemos el número*", f"👤 {data.get('nombre') or 'Paciente'}: +{tel}",
                "(WhatsApp lo tenía oculto)", "📝 " + ' · '.join(cambios), "", f"Atiéndelo desde MedFiles 👉 {link}"]), 'aviso número')

    def _push_medfiles_lead(self, body):
        """POST /api/entrada/bot. Devuelve el JSON de respuesta o None."""
        base, clave = self._medfiles_cfg()
        if not clave:
            print("[CX] MEDFILES_BOT_CLAVE no configurada — lead NO enviado a MedFiles", flush=True)
            return None
        try:
            req = urllib.request.Request(
                f"{base}/api/entrada/bot",
                data=json.dumps(body, ensure_ascii=False).encode(),
                headers={'X-Clave': clave, 'Content-Type': 'application/json',
                         'Accept': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read() or b'{}')
            print(f"[CX] medfiles lead → ok={data.get('ok')} nuevo={data.get('nuevo')} "
                  f"negocio={data.get('negocio')} asesora={(data.get('asesora') or {}).get('nombre')!r}",
                  flush=True)
            return data
        except urllib.error.HTTPError as e:
            err = ''
            try: err = e.read().decode()[:300]
            except: pass
            print(f"[CX] medfiles lead HTTPError {e.code} body={err!r}", flush=True)
        except Exception as e:
            print(f"[CX] medfiles lead error: {e}", flush=True)
        return None

    def _aviso_equipo(self, tels, msg, etiqueta='aviso equipo'):
        """Aviso interno (asesora/Dr.): va por MedFiles, que lo manda por Telegram a quien lo tenga vinculado
        (y por WhatsApp a quien no). Si MedFiles no responde, se manda por WHAPI como antes."""
        dest, vistos = [], set()
        for t in tels or []:
            t = re.sub(r'[^\d]', '', str(t or ''))
            if len(t) >= 10 and t[-10:] not in vistos:
                vistos.add(t[-10:]); dest.append(t)
        if not dest:
            return
        base, clave = self._medfiles_cfg()
        if clave:
            try:
                req = urllib.request.Request(f"{base}/api/equipo/aviso-bot", method='POST',
                    data=json.dumps({'telefonos': dest, 'texto': msg}).encode(),
                    headers={'Authorization': f'Bearer {clave}', 'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=15) as r:
                    print(f"[CX] {etiqueta} → MedFiles/Telegram {json.loads(r.read() or b'{}')}", flush=True)
                return
            except Exception as e:
                print(f"[CX] {etiqueta} MedFiles err: {e} — va por WHAPI", flush=True)
        for t in dest:
            try:
                self.whapi.send_text(t, msg)
            except Exception as e:
                print(f"[CX] {etiqueta} err: {e}", flush=True)

    def _aviso_admin(self, msg):
        """Aviso solo al Dr. (admin/médico en MedFiles, por Telegram), cuando aún no hay asesora ni teléfono."""
        base, clave = self._medfiles_cfg()
        if not clave:
            return
        try:
            req = urllib.request.Request(f"{base}/api/equipo/aviso-bot", method='POST',
                data=json.dumps({'telefonos': [], 'admin': True, 'texto': msg}, ensure_ascii=False).encode(),
                headers={'Authorization': f'Bearer {clave}', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=10) as r:
                print(f"[CX] aviso admin → {json.loads(r.read() or b'{}')}", flush=True)
        except Exception as e:
            print(f"[CX] aviso admin err: {e}", flush=True)

    def _avisar_asesora_y_dr(self, asesora_tel, copias, msg, etiqueta):
        """Todo aviso de un lead va a SU asesora y, en copia, al Dr. (copias que devuelve MedFiles), sin repetir números."""
        self._aviso_equipo([asesora_tel] + list(copias or []), msg, etiqueta)

    def _resumen_hist_mf(self, n=10):
        """Lo último hablado con la paciente en MedFiles (equipo, bot y ella), para que la IA tenga el contexto."""
        out = []
        for m in (getattr(self, '_hist_mf', None) or [])[-n:]:
            t = re.sub(r'\s+', ' ', str((m or {}).get('texto') or '')).strip()
            if not t:
                continue
            quien = 'Ella' if (m or {}).get('dir') == 'entrante' else 'Nosotros'
            out.append(f"• {str((m or {}).get('at') or '')[:10]} {quien}: {t[:220]}")
        return '\n'.join(out)

    def _horas_sin_respuesta(self):
        """Horas desde nuestro último mensaje (equipo o bot) según MedFiles; None si nunca le escribimos."""
        ult = None
        for m in (getattr(self, '_hist_mf', None) or []):
            if (m or {}).get('dir') == 'saliente' and (m or {}).get('at'):
                ult = m['at']
        if not ult:
            return None
        try:
            t = _dt.fromisoformat(str(ult).replace('Z', '+00:00'))
            return (_dt.now(_tz.utc) - t).total_seconds() / 3600
        except Exception:
            return None

    def _nota_coordinadora(self, sender_id, nota, titulo, texto):
        """Nota en su ficha de MedFiles + aviso por Telegram a su coordinadora (copia al Dr.)."""
        base, clave = self._medfiles_cfg()
        if not clave:
            return
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot",
                data=json.dumps({'accion': 'recordar', 'telefono': str(sender_id), 'texto': nota[:290]}, ensure_ascii=False).encode(),
                headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read() or b'{}')
        except Exception as e:
            print(f"[CX-CONOCIDA] nota err: {e}", flush=True)
            return
        tel = re.sub(r'[^\d]', '', str(((d.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if not tel:
            return
        msg = "\n".join([
            titulo,
            f"👤 *{d.get('nombre') or 'Paciente'}*  📱 +" + re.sub(r'[^\d]', '', str(sender_id)),
            "",
            "Escribió: «" + (texto or '')[:300] + "»",
            "",
            f"Escríbele 👉 {base}/crm/whatsapp?persona={d['persona']}" if d.get('persona') else f"Escríbele 👉 {base}/crm",
        ])
        self._avisar_asesora_y_dr(tel, d.get('copias'), msg, 'aviso paciente conocida')

    def _enviar_y_guardar(self, sender_id, sender_name, reply, canal, send):
        if send:
            try:
                self.whapi.send_text(sender_id, reply)
            except Exception as e:
                print(f"[CX-CONOCIDA] send err: {e}", flush=True)
        self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
        return reply

    def _paciente_conocida(self, sender_id, sender_name, text, history, canal, send=True):
        """(8-dic, Dr.) Paciente que ya conocemos escribe:
        - si nos estaba dejando un mensaje para la coordinadora → se lo pasa y confirma;
        - si vuelve después de un rato (4 h sin que le escribamos) → saludo con su nombre + aviso a la coordinadora;
          si solo saludó, le ofrece resolver una pregunta o dejar un mensaje; si preguntó algo, la IA responde debajo del saludo.
        Devuelve el texto enviado, o None para que siga el flujo normal (la IA responde en modo apoyo)."""
        t = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or '').strip()
        if not t or t.startswith('['):
            return None
        nombre = (getattr(self, '_nombre_mf', '') or '').strip()
        if not nombre or not any(c.isalpha() for c in nombre):
            nombre = ''
        coord = (getattr(self, '_coord_nombre', '') or '').strip() or 'tu coordinadora'
        coma = f", {nombre}" if nombre else ''
        ult_bot = next((m.get('content') or '' for m in reversed(history or [])
                        if m.get('role') == 'assistant' and isinstance(m.get('content'), str)), '')
        # 1) Respondió a «déjame tu mensaje»: si no es una pregunta, es el recado para la coordinadora
        if MARCA_DEJA_MENSAJE in ult_bot and not RE_PREGUNTA.search(t):
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if RE_SOLO_CORTESIA.fullmatch(t) or RE_SOLO_SALUDO.fullmatch(t) or re.fullmatch(r'\W*(ok|okey|listo|vale|bueno|dale|s[ií]|no)\W*', t, re.I):
                reply = f"¡Con gusto{coma}! 💙"
            else:
                self._nota_coordinadora(sender_id, 'Mensaje para ti: ' + t[:240], '📝 *Tu paciente te dejó un mensaje*', t)
                reply = DEJADO_CONOCIDA.format(coma=coma, coord=coord)
            print(f"[CX-CONOCIDA] {sender_id}: recado → {coord}", flush=True)
            return self._enviar_y_guardar(sender_id, sender_name, reply, canal, send)
        # 2) Volvió a escribir: saludo una sola vez por regreso (4 h sin que le escribamos)
        horas = self._horas_sin_respuesta()
        if horas is not None and horas < 4:
            return None
        saludo = SALUDO_CONOCIDA.format(nombre=nombre, coord=coord) if nombre else \
            SALUDO_CONOCIDA.replace(', {nombre}', '').format(coord=coord)
        self._nota_coordinadora(sender_id, 'Volvió a escribir: ' + t[:240], '💬 *Tu paciente volvió a escribir*', t)
        if RE_SOLO_SALUDO.fullmatch(t) or RE_SOLO_CORTESIA.fullmatch(t):
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            reply = saludo + '\n\n' + OFRECE_CONOCIDA.format(coord=coord)
            print(f"[CX-CONOCIDA] {sender_id}: saludo + aviso a {coord}", flush=True)
            return self._enviar_y_guardar(sender_id, sender_name, reply, canal, send)
        if not RE_PREGUNTA.search(t):
            # Dijo algo que no es pregunta («ya tengo lo del abono»): ya quedó en la nota para la coordinadora
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            reply = saludo.replace('Ya le aviso a', 'Ya le pasé tu mensaje a').replace('para que te escriba', 'y te escribe') \
                + '\n\n¿Hay algo más en lo que te pueda ayudar mientras tanto? 😊'
            print(f"[CX-CONOCIDA] {sender_id}: saludo + aviso a {coord}", flush=True)
            return self._enviar_y_guardar(sender_id, sender_name, reply, canal, send)
        # Preguntó algo: la IA responde en modo apoyo y el saludo va antes
        self._saludo_conocida = saludo
        print(f"[CX-CONOCIDA] {sender_id}: pregunta → IA responde con saludo y aviso a {coord}", flush=True)
        return None

    def responder_apoyo_pendientes(self):
        """(4-dic, Dr.) Cron cada 5 min: quienes escribieron mientras la asesora tenía la conversación y nadie les
        contestó en 20 min (3 fuera de horario) → el bot responde en modo apoyo y la asesora recibe el aviso."""
        base, clave = self._medfiles_cfg()
        if not clave:
            return []
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot?pendientes=1", headers={
                'X-Clave': clave, 'Accept': 'application/json', 'User-Agent': _BROWSER_UA}, method='GET')
            with urllib.request.urlopen(req, timeout=10) as r:
                pendientes = (json.loads(r.read() or b'{}') or {}).get('pendientes') or []
        except Exception as e:
            print(f"[CX-APOYO] pendientes err: {e}", flush=True)
            return []
        hechos = []
        for p in pendientes[:10]:
            tel = self._tel_valido(p.get('telefono'))
            texto = (p.get('texto') or '').strip()
            if not tel or not texto:
                continue
            ultimo = texto.splitlines()[-1].strip() or texto
            try:
                b = BrainCX()
                b.whapi = self.whapi
                reply = b.process(tel, p.get('nombre') or '', ultimo, 'cirugia', chat_id=p.get('chat_id') or f'{tel}@s.whatsapp.net',
                                  apoyo_cron=True)
                print(f"[CX-APOYO] {tel}: respondido ({len(reply or '')} car.)", flush=True)
                self._avisar_apoyo(tel, texto, reply, p.get('horario'))
                hechos.append(tel)
            except Exception as e:
                print(f"[CX-APOYO] {tel} err: {e}", flush=True)
        return hechos

    def _avisar_apoyo(self, sender_id, texto, reply, horario):
        """Aviso a la asesora (y copia al Dr.): la paciente escribió, nadie le contestó y el bot la atendió."""
        base, clave = self._medfiles_cfg()
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot",
                data=json.dumps({'accion': 'recordar', 'telefono': str(sender_id),
                                 'texto': 'Escribió y nadie le contestó a tiempo: el bot le respondió en modo apoyo. Mensaje: ' + texto[:200]},
                                ensure_ascii=False).encode(),
                headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read() or b'{}')
        except Exception as e:
            print(f"[CX-APOYO] aviso err: {e}", flush=True)
            return
        tel = re.sub(r'[^\d]', '', str(((d.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if not tel:
            return
        msg = "\n".join([
            "💬 *Tu paciente escribió y nadie le respondió*" + ("" if horario else " (fuera de horario)"),
            f"👤 *{d.get('nombre') or 'Paciente'}*  📱 +" + re.sub(r'[^\d]', '', str(sender_id)),
            "",
            "Escribió: «" + texto[:300] + "»",
            "",
            "🤖 El bot le contestó la duda y le dijo que tú le escribes.",
            f"Escríbele 👉 {base}/crm/whatsapp?persona={d['persona']}" if d.get('persona') else f"Escríbele 👉 {base}/crm",
        ])
        self._avisar_asesora_y_dr(tel, d.get('copias'), msg, 'aviso modo apoyo')

    def _recordar_asesora(self, sender_id, texto=''):
        """El paciente dice que no lo han contactado: nota en MedFiles + aviso al WhatsApp de su asesora."""
        base, clave = self._medfiles_cfg()
        if not clave:
            return
        try:
            req = urllib.request.Request(f"{base}/api/entrada/bot",
                data=json.dumps({'accion': 'recordar', 'telefono': str(sender_id), 'texto': texto}, ensure_ascii=False).encode(),
                headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json', 'User-Agent': _BROWSER_UA},
                method='POST')
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read() or b'{}')
        except Exception as e:
            print(f"[CX] recordar asesora err: {e}", flush=True)
            return
        tel = re.sub(r'[^\d]', '', str(((d.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if not tel:
            print("[CX] recordar: asesora sin WhatsApp", flush=True)
            return
        quiere = {'valoracion': 'Valoración con el Dr.', 'asesoria': 'Asesoría virtual gratuita'}.get(d.get('interes') or '', '')
        msg = "\n".join(x for x in [
            "⚠️ *Lead pendiente por atender*",
            "El paciente escribió que *aún no lo han contactado*.",
            "",
            f"👤 *{d.get('nombre') or 'Paciente'}*",
            "📱 +" + re.sub(r'[^\d]', '', str(sender_id)),
            f"📧 {d['email']}" if d.get('email') else None,
            f"✨ {d['procedimiento']}" if d.get('procedimiento') else None,
            f"💬 Quiere: *{quiere}*" if quiere else None,
            "",
            f"Escríbele ya desde MedFiles 👉 {base}/crm/whatsapp?persona={d['persona']}" if d.get('persona') else f"Escríbele ya desde MedFiles 👉 {base}/crm",
        ] if x is not None)
        self._avisar_asesora_y_dr(tel, d.get('copias'), msg, 'recordatorio a asesora')

    def _promo_pedido_datos(self, proc, celular=False, ventajas=True):
        """Pedido de datos de la promo de los cupos (lleva _PROMO_PEDIDO: así el bot sabe qué cirugía escogió).
        Con ventajas=True va primero lo que da tranquilidad (clínica, anestesiólogo, póliza, recuperación…)."""
        combo = len(_promo_lista(proc)) > 1
        return ((_PROMO_VENTAJAS + "\n\n" if ventajas else '') + (_PROMO_COMBO + "\n\n" if combo else '') + "Para *apartar tu cupo*, solo déjame tus datos y una de nuestras coordinadoras" + ("" if combo else " de cirugía plástica") + " te llamará para revisar si "
                + _PROMO_PEDIDO + f" de tu *{proc.lower()}* 💙\n\n👤 *Nombre completo*\n📧 *Correo* (opcional)"
                + ("\n📱 *Número de celular*" if celular else ''))

    def _enviar_promo(self, sender_id, canal, intro, cirugias, pedido, send=True):
        """Manda: intro → imagen(es) de la promo 10 cupos → pedido de datos. Devuelve el texto para el historial
        (con la marca de la imagen, para no mandarla dos veces)."""
        _client = self.instagram if (canal or '').startswith('instagram') else self.whapi
        if send:
            try: _client.send_text(sender_id, intro)
            except Exception as e: print(f"[CX] promo intro err: {e}", flush=True)
            for c in cirugias:
                time.sleep(1.2)
                try:
                    if hasattr(_client, 'send_image'): _client.send_image(sender_id, _PROMO_IMG[c], '')
                    else: _client.send_text(sender_id, _PROMO_IMG[c])
                except Exception as e: print(f"[CX] promo imagen err ({c}): {e}", flush=True)
            time.sleep(1.5)
            try: _client.send_text(sender_id, pedido)
            except Exception as e: print(f"[CX] promo pedido err: {e}", flush=True)
        return '\n\n'.join([intro] + [f"{_PROMO_MARCA_IMG} · {c}: {_PROMO_IMG[c]}" for c in cirugias] + [pedido])

    def _marcar_quiere_cupo(self, sender_id, canal):
        """Escribió «QUIERO MI CUPO» y ya tiene lead: MedFiles la marca 🔥 (lo hace la base al guardar el mensaje);
        aquí se busca su asesora y se le manda el aviso a su asesora y al Dr. para que la llamen ya."""
        base, clave = self._medfiles_cfg()
        if not clave or self._es_canal_instagram(canal):
            return
        body = {'accion': 'completar', 'canal': 'whatsapp', 'chat_id': getattr(self, '_chat_id', '') or None,
                'telefono_chat': str(sender_id)}   # sin nota: la nota 🔥 la pone la base al guardar el mensaje
        req = urllib.request.Request(f"{base}/api/entrada/bot", data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={'X-Clave': clave, 'Content-Type': 'application/json', 'Accept': 'application/json',
                                              'User-Agent': _BROWSER_UA}, method='POST')
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read() or b'{}')
        tel = re.sub(r'[^\d]', '', str(((data.get('asesora') or {}).get('whatsapp')) or os.environ.get('ASESORA_MEDFILES_TEL', '')))
        if not tel:
            return
        link = f"{base}/crm/whatsapp?persona={data['persona']}" if data.get('persona') else f"{base}/crm"
        self._avisar_asesora_y_dr(tel, data.get('copias'), "\n".join([
            "🔥 *QUIERO MI CUPO*", f"👤 {data.get('nombre') or 'Paciente'} escribió *QUIERO MI CUPO*",
            "📞 Llámala ya", "", f"Atiéndela desde MedFiles 👉 {link}"]), 'aviso quiere cupo')

    def _notify_lead(self, fields, sender_id, canal='whatsapp', history=None, ultimo_bot=''):
        """Flujo nuevo: envía el lead a MedFiles + aviso por WhatsApp a la
        asesora única (ASESORA_MEDFILES_TEL). El dedup <24h lo hace el caller
        (_already_notified_cx)."""
        nombre = (fields.get('nombre') or '').strip() or 'Paciente'
        _sin_nombre = _sin_tildes(nombre).lower() in ('paciente', 'sin nombre', 'desconocido', 'desconocida', '.', '-')
        proc = (fields.get('procedimiento') or '').strip() or 'consulta general'
        ciudad = (fields.get('ciudad') or '').strip()
        if ciudad.lower() in ('desconocida', '—', '-'):
            ciudad = ''
        interes_raw = _sin_tildes(' '.join(
            fields.get(k, '') for k in ('interes', 'tipo', 'opcion_elegida', 'prioridad')))
        asesora_tel = re.sub(r'[^\d]', '', os.environ.get('ASESORA_MEDFILES_TEL', ''))

        # ── Urgencia de paciente operado: solo aviso a la asesora, sin lead ──
        if 'urgencia' in interes_raw:
            tel_u = sender_id if not self._es_canal_instagram(canal) else (fields.get('telefono') or sender_id)
            if asesora_tel:
                try:
                    self._aviso_equipo([asesora_tel],
                        f"🚨 URGENCIA (paciente): {nombre} · Tel {tel_u}\n"
                        f"{(fields.get('mensaje') or '').strip()[:200]}")
                except Exception as e:
                    print(f"[CX] aviso urgencia err: {e}", flush=True)
            print("[CX] NOTIFY urgencia — aviso a asesora (sin lead MedFiles)", flush=True)
            return 'URGENCIA'

        # ── Otro tema (no es una paciente de cirugía): aviso a la asesora, sin lead ──
        if 'otro_tema' in interes_raw or 'otro tema' in interes_raw:
            tel_o = re.sub(r'[^\d]', '', str(sender_id if not self._es_canal_instagram(canal) else (fields.get('telefono') or sender_id)))
            if asesora_tel:
                try:
                    self._aviso_equipo([asesora_tel],
                        f"💬 *Mensaje para el equipo* (no es de cirugía)\n👤 {nombre} · 📱 +{tel_o}\n"
                        f"{(fields.get('mensaje') or '').strip()[:300]}")
                except Exception as e:
                    print(f"[CX] aviso otro_tema err: {e}", flush=True)
            print("[CX] NOTIFY otro_tema — aviso a asesora (sin lead MedFiles)", flush=True)
            return 'OTRO_TEMA'

        interes = 'valoracion' if 'valor' in interes_raw or 'consulta' in interes_raw else 'asesoria'
        mod_raw = _sin_tildes(fields.get('modalidad', '') + ' ' + fields.get('opcion_elegida', ''))
        modalidad = ('presencial' if 'presencial' in mod_raw else
                     'virtual' if 'virtual' in mod_raw else None)
        if interes == 'asesoria':
            modalidad = None  # la asesoría siempre es virtual; modalidad aplica a la valoración

        email = None
        _em = re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', fields.get('email', '') or '')
        if not _em:
            _hist_user = ' '.join(m.get('content', '') for m in (history or [])
                                  if m.get('role') == 'user' and isinstance(m.get('content'), str))
            _em = re.search(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', _hist_user)
        if _em:
            email = _em.group(0)

        pauta = (fields.get('pauta') or '').strip()
        if not pauta or _sin_tildes(pauta) in ('no', 'ninguna', 'vacio', 'n/a', '-', '—'):
            pauta = self._pauta_from_history(history)
        # Promo de los cupos: la pauta lleva la cirugía escogida y esa es el procedimiento del lead
        _senos_proc = _senos_de_historial(history)
        if _senos_proc is not None:
            pauta = f"Pauta senos · {_senos_proc}" if _senos_proc else 'Pauta senos'
            if _senos_proc and (not proc or proc == 'consulta general'):
                proc = _senos_proc
        _promo_proc = _promo_de_historial(history)
        if _promo_proc == '' and _promo_otra_cx(history):
            # Vino por la promo pero pidió otra cirugía: no aplica el precio especial
            pauta, _promo_proc = f"{_PAUTA_MAMO_LABEL} · pidió otra cirugía", None
        if _promo_proc is not None:
            pauta = f"{_PAUTA_MAMO_LABEL} · {_promo_proc}" if _promo_proc else _PAUTA_MAMO_LABEL
            if _promo_proc:
                proc = _promo_proc
        financiacion = _sin_tildes(fields.get('financiacion', '')).startswith('si')

        # Teléfono: en WhatsApp el sender_id ES el número. En Instagram el
        # sender_id es un IGSID → solo se usa el número que dio el paciente.
        if self._es_canal_instagram(canal):
            telefono = self._tel_valido(fields.get('telefono'))
            if telefono == re.sub(r'[^\d]', '', str(sender_id)):
                telefono = ''
            if not telefono:
                print("[CX] Instagram sin número de WhatsApp del paciente — lead NO enviado a MedFiles", flush=True)
                return 'SIN_TELEFONO'
        elif getattr(self, '_es_lid', False):
            # Número oculto por WhatsApp: el sender_id es un código; va el número real si ya se sabe
            telefono = self._numero_lid(history) or self._tel_valido(fields.get('telefono'))
            if telefono and len(telefono) > 13:
                telefono = ''
        else:
            telefono = self._tel_valido(sender_id) or self._tel_valido(fields.get('telefono'))

        notas = []
        if pauta:
            notas.append(f"Pauta: {pauta}")
        if financiacion:
            notas.append("Interesado en financiación")
        if self._es_canal_instagram(canal):
            # Llegó por un comentario en una publicación (MedFiles deja el comentario al inicio de la conversación)
            _coment = next((m.get('content') for m in (history or []) if m.get('role') == 'user' and isinstance(m.get('content'), str)
                            and '[Comentó en una publicación de Instagram' in m['content']), None)
            if _coment:
                _c = _coment[_coment.index('[Comentó en una publicación de Instagram'):].split('\n')[0]
                notas.append("Canal: Instagram · llegó por un COMENTARIO → " + _c.replace('[Comentó en una publicación de Instagram', 'comentó en la publicación').replace(']:', ':')[:300])
            elif getattr(self, '_red', 'instagram') == 'tiktok':
                notas.append("Canal: TikTok (mensaje directo)")
            elif getattr(self, '_red', 'instagram') == 'facebook':
                notas.append("Canal: Facebook (Messenger)")
            else:
                notas.append("Canal: Instagram")
        if fields.get('incompleto'):
            notas.append(f"⚠️ DATOS INCOMPLETOS — falta: {fields['incompleto']} (pídeselos)")
        resumen = self._resumen_conversacion(history, ultimo_bot)
        if notas:
            resumen = "Notas del bot: " + ' · '.join(notas) + "\n\n" + resumen

        body = {
            'nombre': '' if _sin_nombre else nombre,
            'telefono': telefono,
            'email': email,
            'ciudad': ciudad or None,
            'procedimiento': proc,
            'interes': interes,
            'modalidad': modalidad,
            'pauta': pauta or None,
            'resumen': resumen,
        }
        # 🔥 (MedFiles la pone primero): en la promo, dejar los datos DESPUÉS de ver la imagen con el precio ya es
        # «quiero mi cupo» (regla del Dr., 23-nov). También si escribió QUIERO MI CUPO. No: lead incompleto del cron.
        _vio_precio = any(_PROMO_MARCA_IMG in (m.get('content') or '') for m in (history or [])
                          if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
        _escribio_quiero = any(m.get('role') == 'user' and isinstance(m.get('content'), str) and _quiere_cupo(m['content'])
                               for m in (history or []))
        _caliente = (pauta or '').startswith('Promo 10 cupos') and not (pauta or '').endswith('pidió otra cirugía') and (_escribio_quiero or (_vio_precio and not fields.get('incompleto')))
        if _caliente:
            body['caliente'] = 'quiero' if _escribio_quiero else 'datos'
        if getattr(self, '_idioma', 'es') == 'en':
            body['idioma'] = 'en'
            body['resumen'] = '🇺🇸 HABLA INGLÉS — atenderlo en inglés\n\n' + (body.get('resumen') or '')
        if self._es_canal_instagram(canal):
            # Instagram: el lead queda en la misma persona que MedFiles creó con la conversación (IGSID)
            # TikTok: MedFiles manda la conversación «cuenta~conversación» (sin «|», que el bot usa en el prefijo [tel|nombre])
            body['chat_id'] = str(sender_id).replace('~', '|') if getattr(self, '_red', 'instagram') == 'tiktok' else sender_id
            body['canal'] = getattr(self, '_red', 'instagram') if getattr(self, '_red', 'instagram') in ('tiktok', 'facebook') else 'instagram'
        elif getattr(self, '_es_lid', False) and self._chat_id:
            # Número oculto (LID): MedFiles encuentra a la persona por el chat, no por el teléfono
            body['chat_id'] = self._chat_id
            body['canal'] = 'whatsapp'
        print(f"[CX] lead → MedFiles interes={interes} modalidad={modalidad} pauta={pauta!r} tel={telefono}", flush=True)
        _resp = self._push_medfiles_lead(body) or {}
        self._ultimo_lead_ok = bool(_resp.get('ok'))
        # WhatsApp de la asesora asignada (se configura en MedFiles → Configuración → Equipo);
        # si no tiene, el de ASESORA_MEDFILES_TEL.
        self._coord_recien = '' if _resp.get('ya_compro') else ((_resp.get('asesora') or {}).get('nombre') or '').strip().split(' ')[0]
        _tel_mf = re.sub(r'[^\d]', '', str(((_resp.get('asesora') or {}).get('whatsapp')) or ''))
        if _tel_mf:
            asesora_tel = _tel_mf

        # Aviso por WhatsApp a la asesora (opcional).
        if asesora_tel:
            if (pauta or '').endswith('pidió otra cirugía'):
                tipo_txt = ('Vino por la promo 10 cupos pero pide OTRA cirugía (no aplica el precio especial) · '
                            + ('Valoración con el Dr.' if interes == 'valoracion' else 'Asesoría virtual gratuita'))
            elif (pauta or '').startswith('Promo 10 cupos'):
                # «QUIERO MI CUPO» solo si lo ESCRIBIÓ (Dr., 23-nov); si solo vio el precio y dejó datos, se dice tal cual
                tipo_txt = ('🔥 Promo 10 cupos: escribió QUIERO MI CUPO. Llámala ya para revisar si cumple los requisitos' if _caliente and _escribio_quiero
                            else '📞 Promo 10 cupos: ya vio el precio y dejó sus datos. Llámala para revisar si cumple los requisitos' if _caliente
                            else '📞 Promo 10 cupos: llámala para revisar si cumple los requisitos')
                if len(_promo_lista(pauta)) > 1:
                    tipo_txt += ' · 🎁 quiere las dos: tiene descuento adicional (dale el valor)'
            elif interes == 'valoracion':
                tipo_txt = 'Valoración con el Dr.' + (f' ({modalidad})' if modalidad else '')
            else:
                tipo_txt = 'Asesoría virtual gratuita'
            _tel_txt = f"+{telefono}" if telefono else ('oculto por WhatsApp — pídeselo' if getattr(self, '_es_lid', False) else 'sin dato')
            _asesora_nom = ((_resp.get('asesora') or {}).get('nombre') or '').strip()
            _base_mf, _ = self._medfiles_cfg()
            _link = f"{_base_mf}/crm/whatsapp?persona={_resp['persona']}" if _resp.get('persona') else f"{_base_mf}/crm"
            # (24-nov, Dr.) Ya compró y escribe por lo mismo: no hay lead nuevo, solo aviso a su asesora; si pide OTRA cirugía: recompra
            _ya_compro, _recompra = bool(_resp.get('ya_compro')), bool(_resp.get('recompra'))
            _compro = (_resp.get('compro') or '').strip()
            msg = "\n".join(x for x in [
                "📩 *Ya es paciente y volvió a escribir*" if _ya_compro
                else "⭐ *Recompra: ya es paciente y quiere otra cirugía*" if _recompra
                else "🔥 *Nuevo lead: QUIERO MI CUPO*" if _caliente and _escribio_quiero else "🆕 *Nuevo lead del asistente*",
                f"🛍️ Ya compró: {_compro}" if (_ya_compro or _recompra) and _compro else None,
                "No se creó lead nuevo: quedó anotado en su negocio vendido. Atiéndela 🙏" if _ya_compro else None,
                "🇺🇸 *HABLA INGLÉS* — atenderlo en inglés" if getattr(self, '_idioma', 'es') == 'en' else None,
                "👤 *Sin nombre* — ⚠️ pídeselo al llamar" if _sin_nombre else f"👤 *{nombre}*",
                f"📱 {_tel_txt}",
                f"📧 {email or 'sin correo'}",
                f"📍 {ciudad or ('Ciudad: pregúntasela al llamar' if (pauta or '').startswith('Promo 10 cupos') else 'ciudad sin dato')}",
                f"✨ {proc}",
                f"💬 Quiere: *{tipo_txt}*" if not _ya_compro else None,
                f"📣 Pauta: {pauta}" if pauta else None,
                f"👩‍💼 Coordinadora: *{_asesora_nom}*" if _asesora_nom else "👩‍💼 Coordinadora: *sin asignar*",
                f"⚠️ *Datos incompletos* — falta: {fields['incompleto']}. Pídeselos." if fields.get('incompleto') else None,
                "",
                f"Atiéndelo desde MedFiles 👉 {_link}",
            ] if x is not None)
            # La asesora y, en copia, el médico/admin (MedFiles → copias) para que esté pendiente
            self._aviso_equipo([asesora_tel] + [c for c in (_resp.get('copias') or []) if c], msg, 'aviso lead MedFiles')
        else:
            print("[CX] asesora sin WhatsApp (ni en MedFiles ni ASESORA_MEDFILES_TEL) — sin aviso", flush=True)

        # CRM viejo solo si se re-activa explícitamente.
        if _LEGACY_CRM:
            try:
                self._notify_lead_legacy(fields, sender_id, canal=canal)
            except Exception as e:
                print(f"[CX] legacy notify err: {e}", flush=True)
        return interes.upper()

    def _notify_lead_legacy(self, fields, sender_id, canal='whatsapp'):
        """LEGACY (CX_LEGACY_CRM=1) — Routing por score y tipo:

        tipo='prediagnostico virtual':
          → asesora específica del slot (del NOTIFY) + Sharon + Central + Dr. Gio
          → Mensaje formato PREDIAGNÓSTICO AGENDADO
          → SÍ avanza turno

        URGENTE  → todos (las 3 asesoras + Sharon + Central) SIN rotar turno
        CALIENTE → asesora en turno (canal según opción) + Sharon + Central, SÍ rota
        TIBIO    → asesora en turno (canal según opción) + Sharon + Central, SÍ rota
        FRÍO     → solo Sharon + Central, NO rota turno

        Canal de turno:
          leads calientes + valoración Dr. Gio (opción 1/2) → canal='cirugia'
          prediagnóstico (canal propio, fuera de _turno_canal) → canal='cirugia_prediag'
        """
        nombre     = fields.get('nombre', '—')
        proc       = fields.get('procedimiento', '—')
        fecha      = fields.get('fecha_deseada') or fields.get('fecha', 'no definida')
        ciudad     = fields.get('ciudad', '—')
        motivacion = fields.get('motivacion', '—')
        opcion     = fields.get('opcion_elegida', '—')
        score      = (fields.get('score') or fields.get('prioridad') or 'CALIENTE').upper()
        tipo       = fields.get('tipo', '').lower()

        # BUG 1 FIX: usar sender_id real si Claude puso un valor corto/inválido
        # (ej. "3", "no especificado", vacío). sender_id siempre es el número real.
        _tel_raw = (fields.get('telefono') or '').strip()
        tel = _tel_raw if len(_tel_raw) >= 7 and _tel_raw.replace('+','').replace('-','').isdigit() else sender_id
        print(f"[CX] tel_raw={_tel_raw!r} → tel={tel!r} (sender_id={sender_id!r})", flush=True)

        # Rotación por temperatura: URGENTE y CALIENTE comparten el turno
        # 'cirugia_caliente'; TIBIO usa su propio turno 'cirugia_tibio'.
        # (El prediagnóstico usa 'cirugia_prediag' en su rama; FRÍO no rota.)
        turno_canal = 'cirugia_tibio' if 'TIBIO' in score else 'cirugia_caliente'
        print(f"[CX] _notify_lead tipo={tipo!r} opcion={opcion!r} turno_canal={turno_canal!r} score={score}", flush=True)

        sharon = os.environ.get('DRA_SHARON', '').strip()
        admin  = os.environ.get('ADMIN_CX', '').strip()
        drgio  = os.environ.get('DRGIO_TEL', '573181800131').strip()

        results = {}
        _assigned_slug = ''  # se asigna en la rama correspondiente para el CRM

        # ── Prediagnóstico virtual agendado — formato especial ────────────
        if 'prediagnostico' in tipo:
            # Prediagnóstico SIEMPRE por rotación — ignorar asesora propuesta por el LLM.
            asesora_slug, _, _ = self._next_asesora('cirugia_prediag')
            asesora_label = ASESORA_LABEL.get(asesora_slug, asesora_slug.capitalize())
            asesora_phone = os.environ.get(ASESORA_ENV.get(asesora_slug, ''), '').strip()
            _presu = (fields.get('presupuesto') or '').strip().lower()
            presu_label = 'Financiamiento' if 'financ' in _presu else 'OK'
            msg = (
                "🔔 Lead interesado en prediagnóstico\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                f"👤 {nombre} ({ciudad})\n"
                f"💉 Procedimiento: {proc}\n"
                f"💰 Presupuesto: {presu_label}\n"
                f"👩 Coordinadora: {asesora_label}\n"
                f"📱 Tel: {tel}\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                "La coordinadora decide si agenda."
            )
            # WA al staff desactivado — notificaciones solo por CORE440 push
            self._set_ultima_asesora(asesora_slug, 'cirugia_prediag')
            print(f"[CX] PREDIAG LEAD → asesora={asesora_slug} presupuesto={presu_label} turno avanzado (push CORE440)", flush=True)
            try:
                canal_crm = 'instagram' if 'instagram' in (canal or '').lower() else 'whatsapp'
                self._upsert_lead_comercial(nombre=nombre, telefono=tel,
                    procedimiento=proc, canal=canal_crm,
                    prioridad='PREDIAGNOSTICO', ciudad=ciudad,
                    observaciones=f"Presupuesto: {presu_label}" + (f" | {motivacion}" if motivacion else ''),
                    asesora_asignada=asesora_slug)
            except Exception as e:
                print(f"[CX] upsert lead_comercial (predia) error: {e}", flush=True)
            self._push_core440_lead(nombre, asesora_slug, canal_crm,
                temperatura=score, procedimiento=proc, ciudad=ciudad,
                fecha_disponible=fecha, tipo_atencion='prediagnostico', telefono=tel)
            return score

        if 'URGENTE' in score:
            # Notifica a LAS TRES asesoras + Sharon + Central. NO avanza turno.
            msg = (
                "🚨 LEAD URGENTE CIRUGÍA\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 {nombre} ({ciudad})\n"
                f"💉 {proc}\n"
                f"📅 Fecha: {fecha}\n"
                f"💭 Motivación: {motivacion}\n"
                f"📋 Eligió: {opcion}\n"
                f"📱 Tel: {tel}\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "🔥 LLAMAR AHORA — no esperar"
            )
            # WA al staff desactivado — notificaciones solo por CORE440 push
            print(f"[CX] URGENTE → push CORE440, turno NO avanza", flush=True)

        elif 'CALIENTE' in score or 'TIBIO' in score:
            # Asesora de turno + Sharon + Central. SÍ avanza turno.
            slug, label, asesora_phone = self._next_asesora(turno_canal)
            emoji = '🔥' if 'CALIENTE' in score else '🌡️'
            tag   = 'CALIENTE' if 'CALIENTE' in score else 'TIBIO'
            cta   = 'Contactar HOY 📞' if 'CALIENTE' in score else 'Seguimiento esta semana 📲'

            if 'CALIENTE' in score:
                msg_asesora = (
                    f"{emoji} LEAD {tag} CIRUGÍA — TE TOCA {label.upper()}\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 {nombre} ({ciudad})\n"
                    f"💉 {proc}\n"
                    f"📅 Fecha: {fecha}\n"
                    f"💭 Motivación: {motivacion}\n"
                    f"📋 Eligió: {opcion}\n"
                    f"📱 Tel: {tel}\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"{cta}"
                )
            else:  # TIBIO
                msg_asesora = (
                    f"{emoji} LEAD {tag} CIRUGÍA — TE TOCA {label.upper()}\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 {nombre} ({ciudad})\n"
                    f"💉 {proc}\n"
                    f"📋 Eligió: {opcion}\n"
                    f"📱 Tel: {tel}\n"
                    "━━━━━━━━━━━━━━━━━━━━━\n"
                    f"{cta}"
                )
            msg_copia = (
                f"{emoji} LEAD {tag} CIRUGÍA — copia\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                f"👤 {nombre} · {proc}\n"
                f"📅 {fecha} · 📍 {ciudad}\n"
                f"💭 {motivacion}\n"
                f"📋 {opcion}\n"
                f"📱 {tel}\n"
                f"👩 Asignado a: {label}\n"
                "━━━━━━━━━━━━━━━━━━━"
            )
            # WA al staff desactivado — notificaciones solo por CORE440 push
            self._set_ultima_asesora(slug, turno_canal)
            _assigned_slug = slug
            print(f"[CX] {tag} → asesora={slug} turno avanzado (push CORE440)", flush=True)

        else:  # FRÍO
            # WA al staff desactivado — notificaciones solo por CORE440 push
            print(f"[CX] FRÍO → push CORE440, turno NO avanza", flush=True)

        sent = {k: (v.get('sent') if isinstance(v, dict) else v) for k, v in results.items()}
        print(f"[CX] notify_lead score={score} results={sent}", flush=True)

        # CRM: upsert en leads_comerciales (no rompe si falla)
        try:
            canal_crm = 'instagram' if 'instagram' in (canal or '').lower() else 'whatsapp'
            self._upsert_lead_comercial(
                nombre=nombre,
                telefono=tel,
                procedimiento=proc,
                canal=canal_crm,
                prioridad=score,
                ciudad=ciudad,
                observaciones=motivacion or '',
                asesora_asignada=_assigned_slug,
            )
        except Exception as e:
            print(f"[CX] upsert lead_comercial error: {e}", flush=True)
        self._push_core440_lead(nombre, _assigned_slug, canal_crm,
            temperatura=score, procedimiento=proc, ciudad=ciudad,
            fecha_disponible=fecha, tipo_atencion=(tipo or 'valoracion'), telefono=tel)
        return score

    @staticmethod
    def _normalizar_tel(tel):
        """Quita todo excepto dígitos: +1 954 740 1442 → 19547401442."""
        import re as _re
        return _re.sub(r'[^\d]', '', str(tel or ''))

    def _upsert_lead_comercial(self, nombre, telefono, procedimiento,
                                canal='whatsapp', prioridad='CALIENTE',
                                ciudad='', observaciones='', asesora_asignada=''):
        """INSERT en leads_comerciales del CRM (proyecto historia-clinica)."""
        import urllib.request, urllib.parse, json as _json
        from datetime import datetime as _dtt, timezone as _tzz
        telefono = self._normalizar_tel(telefono)
        crm_url = os.environ.get('SUPABASE_URL_CRM', '').rstrip('/')
        crm_key = os.environ.get('SUPABASE_KEY_CRM', '')
        if not crm_url or not crm_key or not telefono:
            print(f"[CX] CRM lead upsert skipped (envs/tel missing)", flush=True)
            return
        body = {
            'nombre': nombre or '—',
            'apellido': '',
            'telefono': telefono,
            'procedimiento_interes': procedimiento or '—',
            'como_llego': 'BOT440 — Cirugías',
            'categoria': 'quirurgico',
            'asesora_asignada': asesora_asignada if asesora_asignada in ('bibiana','vanessa','lucero') else None,

            'ciudad': ciudad or '',
            'observaciones': f"Prioridad: {prioridad} | Ciudad: {ciudad or '—'}"
                              + (f" | {observaciones}" if observaciones else ''),
            'etapa': 'lead',
            'score_bot': prioridad or None,
            'fecha_lead': _dtt.now(_tzz.utc).isoformat(),
        }
        url = f"{crm_url}/rest/v1/leads_comerciales?on_conflict=telefono"
        headers = {
            'apikey': crm_key,
            'Authorization': f'Bearer {crm_key}',
            'Content-Type': 'application/json',
            'Prefer': 'resolution=merge-duplicates,return=representation',
        }
        req = urllib.request.Request(url, data=_json.dumps(body).encode(),
                                      headers=headers, method='POST')
        lead_id_creado = None
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                print(f"[CX] CRM lead upsert → {r.status} tel={telefono}", flush=True)
                try:
                    rows = _json.loads(r.read().decode() or '[]')
                    if isinstance(rows, list) and rows:
                        lead_id_creado = rows[0].get('id')
                except Exception:
                    pass
        except Exception as e:
            print(f"[CX] CRM lead upsert err: {e}", flush=True)

        # Vincular conversaciones_440.lead_id ← lead recién creado (mismo proyecto Supabase).
        if lead_id_creado:
            tel = str(telefono)
            base = tel.lstrip('+')
            if base.startswith('57'):
                base = base[2:]
            cands = {tel, base, '57' + base, '+57' + base}
            try:
                ors = ','.join(f'contacto_telefono.eq.{urllib.parse.quote(c)}' for c in cands if c)
                upd_url = (f"{crm_url}/rest/v1/conversaciones_440"
                           f"?lead_id=is.null&or=({ors})")
                upd_req = urllib.request.Request(
                    upd_url, data=_json.dumps({'lead_id': lead_id_creado}).encode(),
                    headers={'apikey': crm_key, 'Authorization': f'Bearer {crm_key}',
                             'Content-Type': 'application/json', 'Prefer': 'return=minimal'},
                    method='PATCH')
                with urllib.request.urlopen(upd_req, timeout=5) as ur:
                    print(f"[CX] conversaciones lead_id link → {ur.status} lead={lead_id_creado}", flush=True)
            except Exception as e:
                print(f"[CX] conversaciones link err: {e}", flush=True)

    # ------------------------------------------------------------------
    # Flujo principal
    # ------------------------------------------------------------------
    @staticmethod
    def _es_repetido(resp, history):
        """Si `resp` empieza casi igual que uno de los 3 últimos mensajes del bot, devuelve ese mensaje (4-dic)."""
        def _n(t):
            t = re.sub(r'<<<.*?(<<<END[A-Z_]*>>>|$)', '', t or '', flags=re.S)
            t = re.sub(r'[^\w]+', ' ', _sin_tildes(t.lower())).strip()
            return re.sub(r'^(hola|claro|entiendo|perfecto|listo|con gusto|excelente)( [a-z]+)?\s+', '', t)
        from difflib import SequenceMatcher
        a = _n(resp)[:140]
        if len(a) < 40:
            return None
        for m in [m for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)][-3:]:
            if SequenceMatcher(None, _n(m['content'])[:140], a).ratio() >= 0.85:
                return m['content']
        return None

    def process(self, sender_id, sender_name, text, canal='cirugia', cuenta_receptora=None, send=True,
                media_url=None, media_tipo=None, media_caption=None, chat_id='', apoyo_cron=False):
        """Procesa el mensaje entrante.

        apoyo_cron: (4-dic) la paciente escribió mientras la asesora tenía la conversación y nadie le contestó a tiempo
                  (cron /cron-apoyo): se responde en «modo apoyo» sin volver a guardar el entrante.

        Args:
            send: Si True (default), envía la respuesta via Instagram/WhatsApp directamente.
                  Si False, NO envía — devuelve el texto de respuesta para que el caller lo envíe.
            media_url/media_tipo: si el entrante es una imagen ya re-hospedada en
                  Storage, se adjuntan a la PRIMERA fila entrante guardada (sin
                  duplicar). media_caption reemplaza el texto persistido (el
                  `text` sigue siendo '[IMAGEN]' para preservar la lógica del bot).
        Returns:
            str — texto visible al paciente (sin bloque NOTIFY). Vacío si no hay reply.
        """
        # Media entrante pendiente de adjuntar a la fila 'entrante' (one-shot).
        self._in_media_url = media_url
        self._in_media_tipo = media_tipo
        self._in_media_caption = media_caption
        print(f"[CX] canal={canal!r} send={send} cuenta={cuenta_receptora!r} {sender_id}: {text[:60]!r}", flush=True)
        # (6-dic, Dr.) Nota de voz: se pasa a texto (core/transcribir) y el bot contesta como si la hubiera escrito.
        # En MedFiles queda el audio con su transcripción («🎤 …»). Si no se puede transcribir, sigue como [AUDIO].
        self._vino_audio = False
        if (text or '').strip() == '[AUDIO]' and media_url:
            try:
                from core.transcribir import transcribir_audio
                _t = transcribir_audio(media_url, contexto=self._ultimo_saliente(sender_id, canal))
            except Exception as _e:
                _t = None
                print(f"[CX] transcribir err: {_e}", flush=True)
            if _t:
                text = _t
                self._in_media_caption = f"🎤 {_t}"
                self._vino_audio = True
        # 4-dic (Dr.): palabras de cirugía mal escritas se leen por cómo suenan («cenos» → senos, «sirugia» → cirugía).
        # El bot trabaja con el texto corregido; en MedFiles se guarda lo que escribió la persona (ver _save_message)
        self._txt_original, self._txt_corregido = text, None
        try:
            from core.ortografia import corregir_cirugias
            _tc = corregir_cirugias(text) if isinstance(text, str) else text
            if _tc != text:
                print(f"[CX] ortografía: {text[:80]!r} → {_tc[:80]!r}", flush=True)
                self._txt_corregido = text = _tc
        except Exception as _e:
            print(f"[CX] ortografía err: {_e}", flush=True)

        # ── Seleccionar token/account de Instagram según cuenta_receptora ──
        # Guardar en self para que _save_message lo use sin tener que
        # propagar el parámetro en cada llamada interna.
        if cuenta_receptora:
            self._cuenta_receptora_activa = cuenta_receptora
        if cuenta_receptora in self._ig_accounts:
            _ig_token = self._ig_tokens.get(cuenta_receptora, '')
            _ig_account = self._ig_accounts.get(cuenta_receptora, '')
            if _ig_token and _ig_account:
                self.instagram = InstagramClient(token=_ig_token, account_id=_ig_account)

        # WhatsApp con "LID" (…@lid): WhatsApp ocultó el número; el sender_id es un código, no un teléfono
        self._chat_id = str(chat_id or '')
        self._es_lid = self._chat_id.endswith('@lid') or len(re.sub(r'\D', '', str(sender_id))) > 13 and not self._es_canal_instagram(canal)
        self._tel_lid = None

        # ── PAUSA MEDFILES: un humano ya tomó la conversación ───────────
        # Si alguien del equipo ya le escribió desde MedFiles, el bot se calla
        # (guarda el entrante y no responde). Solo WhatsApp (el sender_id es un
        # teléfono). Fail-open con timeout corto.
        # (4-dic, Dr.) La pausa dura 2 h desde el último mensaje del equipo. Si escribe en la pausa y nadie le contesta
        # en 20 min (3 fuera de horario), el cron /cron-apoyo la vuelve a pasar por aquí con apoyo_cron=True.
        self._apoyo_cron = bool(apoyo_cron)
        self._no_guardar_entrante = bool(apoyo_cron)
        self._apoyo = False
        self._conocida = False
        self._saludo_conocida = ''
        if not self._es_canal_instagram(canal) and self._medfiles_pausado(sender_id) and not apoyo_cron:
            print(f"[CX] MedFiles pausado=True para {sender_id} — solo guardar entrante", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            return ''
        # Modo apoyo: la asesora ya la atendió → sin bienvenida, menú, promo ni pedirle datos otra vez
        self._modo_apoyo = bool(apoyo_cron or ((getattr(self, '_apoyo', False) or getattr(self, '_conocida', False))
                                               and not self._es_canal_instagram(canal)))
        if self._modo_apoyo:
            print(f"[CX] {sender_id}: modo apoyo (cron={self._apoyo_cron}) coord={getattr(self, '_coord_nombre', '')!r}", flush=True)

        # ── BOT PAUSADO (CRM viejo): guardar entrante y salir sin responder ─
        # Si la asesora marcó este lead como pausado desde el CRM, NO
        # invocamos a Claude ni respondemos — solo registramos el mensaje.
        # Con MedFiles como CRM, la pausa vieja ya no aplica (solo si CX_LEGACY_CRM=1).
        _lead_pause = self._check_lead_crm(sender_id) if _LEGACY_CRM else None
        if _lead_pause and _lead_pause.get('bot_pausado'):
            print(f"[CX] bot_pausado=True para {sender_id} — solo guardar entrante", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            return ''

        # ── OTRO BOT O UNA EMPRESA (no es paciente): no se le contesta; queda en MedFiles para el equipo ──
        self._canal_ig = self._es_canal_instagram(canal)
        if es_bot_o_empresa(text):
            # Solo no se contesta ESTE mensaje (no se bloquea el chat): puede ser la respuesta automática
            # del WhatsApp Business de una paciente a la que le escribimos primero.
            print(f"[CX] {sender_id}: mensaje de bot/empresa — no se responde: {text[:60]!r}", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            return ''

        # ── BOT BLOQUEADO: spam/abuso. Guardar entrante y salir silencioso.
        if self._check_bloqueado(sender_id):
            print(f"[CX] bot_bloqueado=True para {sender_id} — guardar entrante y silencio", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            return ''

        # ── Mensajes especiales: [IMAGEN] / [STICKER] / [MEDIA] ─────────
        # IMAGEN = foto real → orientar al paciente sobre prediag/valoración
        #          (o pedirle guardar si ya agendó)
        # STICKER/REACCIÓN = ignorar si ya cerró, sino dejar pasar a Claude
        # MEDIA = audio/video/documento → mismo trato que IMAGEN
        _s_in = (text or '').strip()
        if _s_in == '[AUDIO]':
            # (4-dic, Dr., caso Yuli) Antes la IA contestaba «Prefiero que me escribas» + el menú 1 o 2 justo cuando la paciente
            # contaba su caso. Ahora: se espera por si escribe algo más y se le pide con calma que lo cuente por escrito.
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if send:
                time.sleep(6)
                if self._hay_entrante_mas_nuevo(sender_id, canal, text):
                    print(f"[CX] {sender_id}: audio y después escribió — responde ese mensaje", flush=True)
                    return ''
            _ult_bot = next((m.get('content') or '' for m in reversed(self._load_history(sender_id, canal=canal))
                             if m.get('role') == 'assistant' and isinstance(m.get('content'), str)), '')
            if 'alcanzo a escucharlo' in _ult_bot:
                return ''   # ya se le pidió por escrito con el audio anterior: no se repite
            reply = ("¡Recibí tu audio! 💙 Por aquí no alcanzo a escucharlo. "
                     "¿Me lo cuentas por escrito? Así te respondo bien a lo que necesitas 😊")
            if send:
                client = self.instagram if canal.startswith('instagram') else self.whapi
                try: client.send_text(sender_id, reply)
                except Exception as e: print(f"[CX] audio reply send err: {e}", flush=True)
            self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
            return reply
        if _s_in in ('[IMAGEN]', '[STICKER]', '[MEDIA]'):
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)

            # ── ANTI-RACE: si llegó texto + media casi simultáneos
            # (típico cuando el paciente saluda + manda foto al mismo
            # tiempo), dormir 2.5s y verificar si hay un mensaje
            # ENTRANTE de TEXTO real reciente del mismo sender. Si lo
            # hay, dejamos que esa otra invocación maneje la respuesta
            # (más rica que el menú de imágenes).
            time.sleep(2.5)
            try:
                _desde = (_dt.now(_tz.utc) - _td(seconds=8)).isoformat()
                _params = (f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}'
                           f'&canal=eq.{urllib.parse.quote(canal)}'
                           f'&direccion=eq.entrante'
                           f'&created_at=gte.{urllib.parse.quote(_desde)}'
                           f'&select=mensaje,created_at&order=created_at.desc&limit=10')
                _url = f'{self.sb_url}/rest/v1/conversaciones_440?{_params}'
                _req = urllib.request.Request(_url, headers=self._sb_headers(), method='GET')
                with urllib.request.urlopen(_req, timeout=5) as _r:
                    _recientes = json.loads(_r.read()) or []
                for _row in _recientes:
                    _m = (_row.get('mensaje') or '').strip()
                    if _m and _m not in ('[MEDIA]', '[IMAGEN]', '[STICKER]'):
                        print(f"[CX] media abort — texto reciente '{_m[:40]}' del mismo sender, deja que text handler responda", flush=True)
                        return ''
            except Exception as _e:
                print(f"[CX] media abort check err: {_e}", flush=True)

            # Cargar contexto fresco (post-sleep) para detectar si ya
            # agendó o ya cerró, y extraer nombre del historial.
            _media_hist = self._load_history(sender_id, canal=canal)
            _nombre = self._extract_name_from_history(_media_hist, sender_name) or ''
            _saludo = f"¡Hola {_nombre}!" if _nombre else "¡Hola!"
            _hist_txt = ' '.join(
                m.get('content', '') if isinstance(m.get('content'), str) else ''
                for m in _media_hist
            ).lower()
            _ya_agendo = ('quedó agendado' in _hist_txt or 'quedo agendado' in _hist_txt
                          or 'tu prediagnóstico quedó' in _hist_txt
                          or 'prediagnóstico agendado' in _hist_txt
                          or '<<<notify>>>' in _hist_txt
                          or 'ya eres parte de #labelleza440' in _hist_txt)
            _lead = self._check_lead_crm(sender_id) or {}
            _etapa_ok = (_lead.get('etapa') or '').lower() in (
                'prediagnostico', 'consulta_agendada', 'pago_consulta',
                'en_consulta', 'vendido', 'servicio_programado', 'completado')
            _agendado = _ya_agendo or _etapa_ok

            # CASO B — STICKER/REACCIÓN
            if _s_in == '[STICKER]':
                if _agendado:
                    # Ya cerró / agendó → no responder, solo guardar
                    print(f"[CX] [STICKER] tras agendamiento — silencio", flush=True)
                    return ''
                # Sino: continuar el flujo normal (no responder menú de imágenes)
                # Reemplazamos por un placeholder ligero para que Claude vea algo
                # natural sin romper el flujo.
                text = '👍'
                _s_in = '👍'
                # Sigue al flujo principal de Claude más abajo
            else:
                # CASO A/C — IMAGEN o MEDIA
                if _agendado:
                    reply = (
                        f"{_saludo} 💙\n"
                        "Nuestra coordinadora de cirugía plástica ya tiene tus datos y te escribirá muy pronto 😊\n"
                        "Guarda tus imágenes para mostrárselas ✨"
                    )
                else:
                    reply = (
                        f"{_saludo} 💙 Por aquí no puedo revisar fotos ni videos, pero tu caso "
                        "lo pueden revisar contigo:\n\n"
                        "✅ *Asesoría virtual gratuita* 💻\n"
                        "Con nuestra coordinadora de cirugía plástica, por videollamada y sin compromiso.\n\n"
                        "✅ *Valoración con el Dr. Gio* 👨‍⚕️\n"
                        "Presencial *$250.000* · Virtual *$160.000*.\n\n"
                        "¿Cuál te gustaría? 😊"
                    )
                if send:
                    client = self.instagram if canal.startswith('instagram') else self.whapi
                    try: client.send_text(sender_id, reply)
                    except Exception as e: print(f"[CX] media reply send err: {e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                return reply
        history = self._load_history(sender_id, canal=canal)
        _is_first_time = len(history) == 0 and not getattr(self, '_modo_apoyo', False)
        # ── VENDEDOR / OTRO TEMA (8-dic, Dr., caso Exequiel): ya se le dijo «le paso tu mensaje al equipo» y se avisó.
        # Lo que siga escribiendo queda en la conversación para el equipo, pero el bot no le sigue contestando
        # (salvo que pregunte por una cirugía, una cita o un precio: ahí sí es una posible paciente).
        _bots_ot = [m.get('content') or '' for m in history if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
        if any('<<<NOTIFY' in b and 'otro_tema' in b.lower() for b in _bots_ot) \
                and not any('<<<NOTIFY' in b and not re.search(r'otro_tema|urgencia', b, re.I) for b in _bots_ot) \
                and not _clave_vend(text) and not _zona_vend(text) \
                and not re.search(r'cirug|operar|operaci|valoraci|asesor[ií]a|cita|precio|cu[aá]nto (cuesta|vale)|procedimiento', text or '', re.I):
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            print(f"[CX] {sender_id}: otro tema (vendedor/proveedor) ya avisado — sin respuesta", flush=True)
            return ''
        # ── FELICITACIÓN (13-dic, Dr.): «Feliz día doc», «feliz cumpleaños», «bendiciones» como primer mensaje no es una paciente
        # preguntando: un gracias corto, sin la bienvenida larga del Centro de Atención (casos 7 y 8-dic).
        _tf = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or '').lower())
        if _is_first_time and len(_tf) < 400 and re.search(r'feliz (dia|cumple\w*|navidad|ano|semana)|felicidades|felicitaciones|'
                                                          r'bendicion\w*|dios (te|lo|le|los) bendiga|que (los )?deseos', _tf) \
                and not _RE_CX_CAMPANA.search(_tf) and not re.search(r'\?|precio|cuanto|valoraci|cita', _tf):
            reply = "¡Mil gracias por tu mensaje! 💙 Se lo hago llegar al Dr. Gio. Y si algún día quieres información de alguna cirugía, aquí estoy 😊"
            print(f"[CX] FELICITACIÓN (primer mensaje) → gracias corto {sender_id}", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if send:
                _client = self.instagram if canal.startswith('instagram') else self.whapi
                try: _client.send_text(sender_id, reply)
                except Exception as _e: print(f"[CX] felicitación send err: {_e}", flush=True)
            self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
            return reply
        # ── PACIENTE CONOCIDA (8-dic, Dr.): saludo por su nombre, aviso a su coordinadora y «déjame tu mensaje» ──
        if getattr(self, '_modo_apoyo', False) and not getattr(self, '_apoyo_cron', False):
            _r = self._paciente_conocida(sender_id, sender_name, text, history, canal, send)
            if _r is not None:
                return _r
        _promo_on = _promo_activa() and not getattr(self, '_modo_apoyo', False)

        # ── PROMO 10 CUPOS (noviembre) ─────────────────────────────────────
        # Si el PRIMER mensaje habla de los cupos / la promo / el precio especial,
        # se confirma la promo sin dar precio (lo da la asesora) y sigue el flujo normal.
        if _is_first_time and _promo_on:
            _txt_promo = _sin_tildes(text or '')
            if any(kw in _txt_promo for kw in _PAUTA_MAMO_KW):
                print(f"[CX] PROMO 10 CUPOS detectada → {sender_id}: {text[:60]!r}", flush=True)
                _elec0 = _promo_eleccion(text)
                if _elec0:
                    # Ya dijo cuál quiere: la bienvenida, la imagen de la promo (con el precio) y el pedido de datos
                    _proc0 = ' y '.join(_elec0) if isinstance(_elec0, list) else _elec0
                    _cel0 = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
                        or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
                    _intro0 = (PROMO_BIENVENIDA.split('¡Sí!')[0]
                               + "¡Sí! Por lo que queda del año tenemos *10 cupos con precio especial* ✨ para *liposucción* y "
                               "*mamoplastia de aumento*, para las personas que *tengan indicación y cumplan los requisitos* 💙\n\n"
                               "Mira tu cupo 👇")
                    self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                    reply = self._enviar_promo(sender_id, canal, _intro0, _promo_lista(_elec0),
                                               self._promo_pedido_datos(_proc0, _cel0), send)
                    self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                    return reply
                else:
                    reply = PROMO_BIENVENIDA
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                if send:
                    _client = self.instagram if canal.startswith('instagram') else self.whapi
                    try: _client.send_text(sender_id, reply)
                    except Exception as _e: print(f"[CX] promo cupos reply err: {_e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                return reply

        # ── PROMO 10 CUPOS: escogió liposucción o mamoplastia → se le piden los datos ──
        if not _is_first_time and _promo_on:
            _ult_b = next((m.get('content') for m in reversed(history or []) if m.get('role') == 'assistant'
                           and isinstance(m.get('content'), str)), '') or ''
            _elec = _promo_eleccion(text) if any(q in _ult_b for q in _PROMO_PREGUNTAS) and '?' not in (text or '') \
                and not self._mensaje_previo_sin_respuesta(history) else None
            if _elec:
                _proc_p = ' y '.join(_elec) if isinstance(_elec, list) else _elec
                _cel = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
                    or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
                print(f"[CX] PROMO 10 CUPOS eligió {_proc_p} → {sender_id} (se envía la imagen)", flush=True)
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                if self._llego_otro_mientras_espera(sender_id, canal, text, send, False):
                    return ''
                reply = self._enviar_promo(sender_id, canal, "¡Excelente! ✨ Mira tu cupo con *precio especial* 👇",
                                           _promo_lista(_elec), self._promo_pedido_datos(_proc_p, _cel), send)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                return reply

        # ── PROMO 10 CUPOS: escribió «QUIERO MI CUPO» (lo que pide la imagen) ──
        # Si ya dejó sus datos (lead creado): se marca 🔥 en MedFiles y se le avisa a su asesora para que la llame ya.
        if not _is_first_time and _promo_on and _quiere_cupo(text) and _promo_de_historial(history) is not None:
            _bots_q = ' '.join(m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
            _pp_q = _promo_de_historial(history)
            if '<<<NOTIFY' not in _bots_q and _pp_q and not self._es_canal_instagram(canal):
                # Ya escogió la cirugía y dice QUIERO MI CUPO sin dejar datos (idea del Dr., 23-nov): el lead 🔥 se crea
                # YA con su número de WhatsApp; nombre y ciudad se piden, pero no se esperan (la asesora los completa al llamar).
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                _hist_q = list(history or []) + [{'role': 'user', 'content': text}]
                _nom_q = self._extract_name_from_history(_hist_q, sender_name) or ''
                _f_q = {'nombre': _nom_q, 'procedimiento': _pp_q, 'interes': 'asesoria',
                        'pauta': f"{_PAUTA_MAMO_LABEL} · {_pp_q}", 'incompleto': 'nombre (escribió QUIERO MI CUPO)'}
                self._ultimo_lead_ok = None
                try: self._notify_lead(_f_q, sender_id, canal=canal, history=_hist_q, ultimo_bot='')
                except Exception as _e: print(f"[CX] quiero cupo lead err: {_e}", flush=True)
                _cel_q = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text))
                reply = (f"¡Listo! 💙 Ya quedó tu solicitud para tu cupo de *{_pp_q.lower()}* ✅\n\n"
                         "Una de nuestras coordinadoras de cirugía plástica te va a *llamar a este número* 📞 para revisar si cumples los requisitos. "
                         "Si no alcanzas a contestar, te escribe por aquí.\n\n"
                         + ("Como WhatsApp no nos muestra tu número, escríbeme tu *celular* para poder llamarte 📱\n\n" if _cel_q else '')
                         + "Para que te salude por tu nombre, ¿me dices tu *nombre*? 😊")
                if send:
                    _client = self.whapi
                    try: _client.send_text(sender_id, reply)
                    except Exception as _e: print(f"[CX] quiero cupo (sin datos) err: {_e}", flush=True)
                # Nota interna con NOTIFY: evita crear el lead dos veces; lo que escriba después se agrega al lead
                _bloque_q = '\n'.join(f"{k}: {v}" for k, v in _f_q.items() if k != 'incompleto')
                self._save_message(sender_id, sender_name, reply + '\n\n<<<NOTIFY>>>\n' + _bloque_q + '\n<<<END>>>',
                                   'saliente', 'bot', canal=canal)
                return reply
            if '<<<NOTIFY' in _bots_q:
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                reply = ("¡Ya estás en la lista! 💙 Tu coordinadora de cirugía plástica ya tiene tus datos y *te llamará muy pronto* "
                         "para revisar si cumples los requisitos 😊")
                if send:
                    _client = self.instagram if canal.startswith('instagram') else self.whapi
                    try: _client.send_text(sender_id, reply)
                    except Exception as _e: print(f"[CX] quiero cupo reply err: {_e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                try: self._marcar_quiere_cupo(sender_id, canal)
                except Exception as _e: print(f"[CX] quiero cupo aviso err: {_e}", flush=True)
                return reply

        # ── PROMO 10 CUPOS: deja su NOMBRE (lo único que se pide; regla del Dr., 23-nov) → lead 🔥 de una ──
        # El teléfono ya lo tenemos (escribe por WhatsApp); el correo es opcional y la ciudad la pregunta la asesora.
        if not _is_first_time and _promo_on and not self._es_canal_instagram(canal):
            _bots_n = [m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
            _pp_n = _promo_de_historial(history)
            _np = _nombre_promo(text) if (_pp_n and _bots_n and _PROMO_PEDIDO in _bots_n[-1]
                                          and not any('<<<NOTIFY' in b for b in _bots_n)) else None
            if _np:
                _nom_n, _em_n, _resto_n = _np
                _ciu_n = self._ciudad_from_history([{'role': 'user', 'content': text}])
                if _ciu_n and _nom_n.lower().endswith(' ' + _ciu_n.lower()):
                    _nom_n = _nom_n[: -len(_ciu_n) - 1].strip()
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                _hist_n = list(history or []) + [{'role': 'user', 'content': text}]
                _f_n = {'nombre': _nom_n, 'email': _em_n, 'ciudad': _ciu_n, 'procedimiento': _pp_n,
                        'interes': 'asesoria', 'pauta': f"{_PAUTA_MAMO_LABEL} · {_pp_n}"}
                print(f"[CX] PROMO 10 CUPOS dejó su nombre → lead 🔥 {sender_id}: {_nom_n!r}", flush=True)
                self._ultimo_lead_ok = None
                try: self._notify_lead(_f_n, sender_id, canal=canal, history=_hist_n, ultimo_bot=_bots_n[-1])
                except Exception as _e: print(f"[CX] promo lead (nombre) err: {_e}", flush=True)
                _primero = _nom_n.split()[0] if _nom_n else ''
                reply = (f"¡Listo{', ' + _primero if _primero else ''}! 💙 Ya quedó tu solicitud para tu cupo de *{_pp_n.lower()}* ✅\n\n"
                         "Una de nuestras coordinadoras de cirugía plástica te va a *llamar a este número* 📞 para revisar si cumples los requisitos "
                         "para el *precio especial*. Si no alcanzas a contestar, te escribe por aquí 😊\n\n"
                         "Mientras tanto, conoce *resultados reales y testimonios* del Dr. Gio:\n"
                         "📸 Instagram: *@drgiovannifuentes*\n🌐 Web: *www.drgio440.com*\n\n"
                         "*Ya eres parte de #LAbelleza440* ✨")
                if send:
                    try: self.whapi.send_text(sender_id, reply)
                    except Exception as _e: print(f"[CX] promo cierre err: {_e}", flush=True)
                _bloque_n = '\n'.join(f"{k}: {v}" for k, v in _f_n.items() if v)
                self._save_message(sender_id, sender_name, reply + '\n\n<<<NOTIFY>>>\n' + _bloque_n + '\n<<<END>>>',
                                   'saliente', 'bot', canal=canal)
                return reply

        # ── PROMO 10 CUPOS en una conversación que ya venía (4-dic, caso Yadira): «estoy interesada en uno de los 10 cupos»
        # cuando ya había escrito antes → antes recibía la respuesta general; ahora va el menú de la promo (o la imagen si dijo cuál)
        if not _is_first_time and _promo_on:
            _bots_pc = [m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
            _txp = _sin_tildes(text or '')
            if (any(kw in _txp for kw in _PAUTA_MAMO_KW) and not any('<<<NOTIFY' in b for b in _bots_pc)
                    and _promo_de_historial(history) is None
                    and not any(_PROMO_MARCA_IMG in b or any(q in b for q in _PROMO_PREGUNTAS) for b in _bots_pc[-6:])):
                print(f"[CX] PROMO 10 CUPOS (conversación abierta) → {sender_id}: {text[:60]!r}", flush=True)
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                _el_pc = _promo_eleccion(text)
                if _el_pc:
                    _proc_pc = ' y '.join(_el_pc) if isinstance(_el_pc, list) else _el_pc
                    _cel_pc = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
                        or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
                    reply = self._enviar_promo(sender_id, canal,
                                               "¡Sí! 💙 Por lo que queda del año tenemos *10 cupos con precio especial* ✨ para las personas que "
                                               "*tengan indicación y cumplan los requisitos*.\n\nMira tu cupo 👇",
                                               _promo_lista(_el_pc), self._promo_pedido_datos(_proc_pc, _cel_pc), send)
                else:
                    reply = '¡Sí!' + PROMO_BIENVENIDA.split('¡Sí!', 1)[1]
                    if send:
                        _client = self.instagram if canal.startswith('instagram') else self.whapi
                        try: _client.send_text(sender_id, reply)
                        except Exception as _e: print(f"[CX] promo (conv abierta) err: {_e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                return reply

        # ── PROMO 10 CUPOS: pregunta precio → se le da el precio especial de la imagen (cambio del Dr., 23-nov;
        # antes, 10-nov, no se daba) y se le piden los datos. Otras cirugías siguen el flujo normal.
        if not _is_first_time and _promo_on and '<<<NOTIFY' not in ' '.join(
                m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)):
            _pp = _promo_de_historial(history)
            _tx = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or ''))
            _ult_bots = [m.get('content') or '' for m in (history or []) if m.get('role') == 'assistant'
                         and isinstance(m.get('content'), str)][-3:]
            _precio_ya = any('precio especial* de los *10 cupos*' in b or '*10 cupos con precio especial* (cirug' in b for b in _ult_bots)
            if _precio_ya:
                print(f"[CX] {sender_id}: precio promo ya dado hace poco — no se repite, responde la IA", flush=True)
            if _pp is not None and not _precio_ya and not _RE_OTRA_CX.search(_tx) and re.search(r'cuanto (cuesta|vale|sale|me sale|es el (valor|precio)|seria|cobran)|precio|\bvalor\b|\bcuesta\b|\bvale\b|costo|tarifa|descuento', _tx):
                from core.pasos_cx import clave_de
                _k = clave_de(_tx)
                if _k in (None, 'lipoescultura', 'mamoplastia_aumento'):
                    _e = _PROMO_LIPO if _k == 'lipoescultura' else _PROMO_MAMO if _k == 'mamoplastia_aumento' else (_pp or None)
                    if not _e:
                        _e2 = _promo_eleccion(_tx)
                        _e = (' y '.join(_e2) if isinstance(_e2, list) else _e2) if _e2 else None
                    self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                    if _e:
                        _cel = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
                            or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
                        _precio = ("El *precio especial* de los *10 cupos* (cirugías hasta el 31 de diciembre):\n"
                                   + '\n'.join('• ' + _PROMO_PRECIO[c] for c in _promo_lista(_e))
                                   + "\n\nAplica si tienes la *indicación médica* y *cumples los requisitos* 💙 "
                                   "También hay *planes de financiación* con Finanmed (sujetos a aprobación de crédito).")
                        _ya_img = any(_PROMO_MARCA_IMG in (m.get('content') or '') for m in (history or [])
                                      if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
                        reply = self._enviar_promo(sender_id, canal, _precio, [] if _ya_img else _promo_lista(_e),
                                                   self._promo_pedido_datos(_e, _cel, ventajas=False), send)
                    else:
                        # (6-dic, Dr.) Pregunta el precio sin escoger: también van las imágenes de la promo (las dos), una sola vez
                        _ya_img2 = any(_PROMO_MARCA_IMG in (m.get('content') or '') for m in (history or [])
                                       if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
                        reply = self._enviar_promo(
                            sender_id, canal,
                            ("Estos son los *10 cupos con precio especial* (cirugías hasta el 31 de diciembre):\n"
                             + '\n'.join('• ' + v for v in _PROMO_PRECIO.values())
                             + "\n\nAplica si tienes la *indicación médica* y *cumples los requisitos* 💙 "
                             "Y si te haces *las dos*, tienes un *descuento adicional* 🎁"),
                            [] if _ya_img2 else [_PROMO_LIPO, _PROMO_MAMO],
                            _PROMO_PREGUNTA + "\n" + _PROMO_MENU + "\n\n" + _PROMO_ESCRIBE, send)
                    print(f"[CX] PROMO 10 CUPOS pregunta precio → con precio ({_e or 'sin escoger'}) {sender_id}", flush=True)
                    self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                    return reply

        # ── PAUTA INTERNACIONAL: saludo propio (todo empieza sin viajar; plan todo incluido) ──
        if _is_first_time and any(k in _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or '')) for k in _INTER_KW):
            print(f"[CX] PAUTA INTERNACIONAL → {sender_id}: bienvenida", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if send:
                _client = self.instagram if canal.startswith('instagram') else self.whapi
                try: _client.send_text(sender_id, INTER_BIENVENIDA)
                except Exception as _e: print(f"[CX] internacional send err: {_e}", flush=True)
            self._save_message(sender_id, sender_name, INTER_BIENVENIDA, 'saliente', 'bot', canal=canal)
            return INTER_BIENVENIDA

        # ── PAUTA SENOS: bienvenida del experto con menú, y al escoger, su técnica + fotos de resultados ──
        _tx_s = _sin_tildes(re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or ''))
        _senos_reply, _senos_clave = None, None
        if _is_first_time and any(k in _tx_s for k in _SENOS_KW):
            _senos_clave = _senos_eleccion(_tx_s.replace('cirugia de senos', ''))
            if not _senos_clave:
                _senos_reply = SENOS_BIENVENIDA
        elif not _is_first_time and '?' not in (text or '') and not self._mensaje_previo_sin_respuesta(history):
            _ult_s = next((m.get('content') for m in reversed(history or []) if m.get('role') == 'assistant'
                           and isinstance(m.get('content'), str)), '') or ''
            if _SENOS_PREGUNTA in _ult_s:
                _senos_clave = _senos_eleccion(text)
        # (14-dic, Dr., caso Carolina Maestre) Pregunta el precio sin haber escogido cuál: primero se le pregunta cuál cirugía
        # (texto fijo, sin pasar por la IA, que a veces daba todos los valores o el de otra cirugía)
        if not _is_first_time and not _senos_clave and not _senos_reply and _senos_de_historial(history) == '':
            from core.fichas_cx import pide_precio as _pp0
            from core.pasos_cx import clave_de as _cd0
            if _pp0(text) and not _cd0(text) and not re.search(r'(^|\D)[1-5](\D|$)', _tx_s):
                _senos_reply = ("¡Claro! 💙 El valor depende de la cirugía. Cuéntame cuál te interesa y te digo desde cuánto 😊\n\n"
                                + SENOS_BIENVENIDA[SENOS_BIENVENIDA.index('¿Qué'):])
        if _senos_clave and not _senos_reply:
            _senos_reply = SENOS_EXPERTO[_senos_clave][1]
            # (14-dic, Dr.) Si antes preguntó el precio, al escoger se le da el valor «desde» de esa cirugía
            # (el aumento con la promo vigente ya lleva su imagen con el precio especial)
            from core.fichas_cx import pide_precio as _pp, bloque_precio as _bp
            _pidio_precio = _pp(text) or any(_pp(m.get('content') or '') for m in (history or [])[-4:]
                                             if m.get('role') == 'user' and isinstance(m.get('content'), str))
            if _pidio_precio and not (_senos_clave == 'mamoplastia_aumento' and _promo_on) and _bp([_senos_clave]):
                _senos_reply = _bp([_senos_clave]) + '\n\n' + _senos_reply
            if _is_first_time:   # ya dijo cuál en el primer mensaje: presentación del Dr. + su técnica
                _senos_reply = SENOS_BIENVENIDA.split('\n\n')[0] + '\n\n' + _senos_reply
        # 4-dic (Dr.): en la pauta de senos escoge *aumento* y la promo está vigente → después de la explicación del Dr.,
        # se le cuenta que para mamoplastia de aumento están los 10 cupos: imagen de la promo y pedido del nombre
        if _senos_reply and _senos_clave == 'mamoplastia_aumento' and _promo_on and not any(
                '<<<NOTIFY' in (m.get('content') or '') or _PROMO_MARCA_IMG in (m.get('content') or '')
                for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)):
            print(f"[CX] PAUTA SENOS → aumento + promo 10 cupos → {sender_id}", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if self._llego_otro_mientras_espera(sender_id, canal, text, send, _is_first_time):
                return ''
            _client = self.instagram if canal.startswith('instagram') else self.whapi
            if send:
                try: _client.send_text(sender_id, _senos_reply)
                except Exception as _e: print(f"[CX] senos aumento send err: {_e}", flush=True)
                time.sleep(1.2)
            _cel_s = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
                or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
            _promo_s = self._enviar_promo(sender_id, canal,
                                          "✨ Y para *mamoplastia de aumento* tenemos disponibles los *10 cupos con precio especial* "
                                          "por lo que queda del año, para las personas que *tengan indicación y cumplan los requisitos* 💙\n\nMira tu cupo 👇",
                                          [_PROMO_MAMO], self._promo_pedido_datos(_PROMO_MAMO, _cel_s), send)
            reply = _senos_reply + '\n\n' + _promo_s
            self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
            return reply
        if _senos_reply:
            print(f"[CX] PAUTA SENOS → {sender_id}: {('eligió ' + _senos_clave) if _senos_clave else 'bienvenida'}", flush=True)
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if self._llego_otro_mientras_espera(sender_id, canal, text, send, _is_first_time):
                return ''
            _client = self.instagram if canal.startswith('instagram') else self.whapi
            _partes = [_senos_reply]
            # Fotos de resultados: apagadas por ahora en esta pauta (pedido del Dr., 11-nov). Para prenderlas: _SENOS_FOTOS = True
            _fotos_s = self._fotos_resultados(_senos_clave, texto=self._texto_reciente(history, text)) if (_senos_clave and _SENOS_FOTOS) else []
            if _senos_clave:
                _partes.append(CIERRE_DUDAS)
            if send:
                for _k, _pt in enumerate(_partes):
                    try: _client.send_text(sender_id, _pt)
                    except Exception as _e: print(f"[CX] senos send err: {_e}", flush=True)
                    if _k == 0 and _fotos_s:
                        if len(_partes) > 1: time.sleep(1.2)
                        for _t, _u in _fotos_s:
                            try:
                                if hasattr(_client, 'send_image'): _client.send_image(sender_id, _u, _t)
                                else: _client.send_text(sender_id, f"📸 {_t}: {_u}")
                            except Exception as _e: print(f"[CX] senos foto err: {_e}", flush=True)
                            time.sleep(1.5)
                    elif _k < len(_partes) - 1:
                        time.sleep(1.2)
            reply = '\n\n'.join(_partes[:1] + [f"📸 {t}: {u}" for t, u in _fotos_s] + _partes[1:])
            self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
            return reply

        # ── DETECCIÓN DE REFERIDO ──────────────────────────────────────────
        # Si el PRIMER mensaje menciona el nombre de una asesora, la asignamos
        # directamente (sin pasar por la rotación).
        # LEGACY: el flujo nuevo tiene una sola asesora (MedFiles asigna).
        if _LEGACY_CRM and _is_first_time:
            _txt_ref = (text or '').lower()
            for _old_c, _new_c in [('á','a'),('é','e'),('í','i'),('ó','o'),('ú','u'),('ü','u'),('ñ','n')]:
                _txt_ref = _txt_ref.replace(_old_c, _new_c)
            _referido_slug = ''
            for _slug in ('bibiana', 'lucero', 'vanessa'):
                if _slug in _txt_ref:
                    _referido_slug = _slug
                    break
            if _referido_slug:
                _ref_label = ASESORA_LABEL.get(_referido_slug, _referido_slug.capitalize())
                print(f"[CX] REFERIDO detectado → asesora={_referido_slug} texto={text[:60]!r}", flush=True)
                reply = (
                    f"¡Hola! Gracias por contactarnos 🎉\n"
                    f"Te vamos a conectar con {_ref_label}\n"
                    "quien te atenderá muy pronto ✨\n"
                    "La Belleza 440 ✨"
                )
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                if send:
                    _client = self.instagram if canal.startswith('instagram') else self.whapi
                    try: _client.send_text(sender_id, reply)
                    except Exception as _e: print(f"[CX] referido reply err: {_e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                # Notificar a la asesora del referido (+ Sharon + Admin + Dr. Gio)
                _ref_phone = os.environ.get(ASESORA_ENV.get(_referido_slug, ''), '').strip()
                _ref_sharon = os.environ.get('DRA_SHARON', '').strip()
                _ref_admin  = os.environ.get('ADMIN_CX', '').strip()
                _ref_drgio  = os.environ.get('DRGIO_TEL', '573181800131').strip()
                _ref_msg = (
                    f"🎁 REFERIDO DIRECTO — {_ref_label.upper()}\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"📱 Tel: {sender_id}\n"
                    f"💬 Mensaje: {text[:120]}\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"Este lead te mencionó a ti 💙\n"
                    "Asignado directamente sin rotación."
                )
                self._aviso_equipo([_ref_phone, _ref_sharon, _ref_admin, _ref_drgio], _ref_msg, 'referido notify')
                # CRM upsert con la asesora asignada directamente
                _ref_canal_crm = 'instagram' if 'instagram' in (canal or '').lower() else 'whatsapp'
                _ref_tel_norm = self._normalizar_tel(sender_id)
                try:
                    self._upsert_lead_comercial(
                        nombre='—', telefono=_ref_tel_norm,
                        procedimiento='—', canal=_ref_canal_crm,
                        prioridad='CALIENTE',
                        observaciones=f"Referido por {_ref_label} — primer mensaje: {text[:80]}",
                        asesora_asignada=_referido_slug,
                    )
                except Exception as _e:
                    print(f"[CX] referido upsert err: {_e}", flush=True)
                # Push CORE440
                self._push_core440_lead(
                    '—', _referido_slug, _ref_canal_crm,
                    temperatura='caliente', tipo_atencion='referido', telefono=sender_id,
                )
                return reply

        # Detectar si el paciente regresa después de 4+ horas mirando el
        # created_at del último mensaje en conversaciones_440.
        ultima_interaccion = None
        if history and self.sb_url and self.sb_key:
            try:
                _u_url = (f'{self.sb_url}/rest/v1/conversaciones_440?'
                          f'contacto_telefono=eq.{urllib.parse.quote(sender_id)}'
                          f'&canal=eq.{urllib.parse.quote(canal)}'
                          f'&select=created_at&order=created_at.desc&limit=1')
                _req = urllib.request.Request(_u_url, headers=self._sb_headers(), method='GET')
                with urllib.request.urlopen(_req, timeout=5) as r:
                    _rows = json.loads(r.read())
                if _rows and _rows[0].get('created_at'):
                    _raw = _rows[0]['created_at'].replace('Z', '+00:00')
                    ultima_interaccion = _dt.fromisoformat(_raw)
                    if ultima_interaccion.tzinfo is None:
                        ultima_interaccion = ultima_interaccion.replace(tzinfo=_tz.utc)
            except Exception as e:
                print(f"[CX] ultima_interaccion err: {e}", flush=True)
                ultima_interaccion = None

        es_regreso = False
        if ultima_interaccion and not getattr(self, '_modo_apoyo', False):
            if _dt.now(_tz.utc) - ultima_interaccion > _td(hours=4):
                es_regreso = True

        # Paciente recurrente — lookup si es first-time o regreso.
        paciente = (self._check_paciente_recurrente(sender_id)
                    if (_is_first_time or es_regreso) else None)
        paciente_ctx = ''
        if es_regreso and paciente:
            _nombre = paciente.get('nombre') or ''
            _servicios = paciente.get('servicios_interes') or []
            _servicio = _servicios[0] if isinstance(_servicios, list) and _servicios else (_servicios or '')
            paciente_ctx = (
                "\n\n[SISTEMA — PACIENTE QUE REGRESA]\n"
                f"Nombre: {_nombre or '—'}\n"
                f"Último servicio de interés: {_servicio or '—'}\n"
                "→ NO uses la bienvenida completa.\n"
                "→ Saluda con:\n\n"
                f"  '¡Hola{' ' + _nombre if _nombre else ''}! 💙\n"
                "   Qué bueno verte de nuevo 😊\n"
                "   ¿En qué te puedo ayudar hoy?'\n\n"
                "→ Luego espera la respuesta.\n"
                "→ NO repitas el flujo completo."
            )
            _is_first_time = False
            print("[CX] paciente regresa (>4h, history no vacío) — saludo corto", flush=True)

        # Regreso (>4h) de un lead NO registrado: retomar el tema del historial.
        elif es_regreso and not paciente:
            paciente_ctx = (
                "\n\n[SISTEMA — PACIENTE QUE REGRESA (>4h)]\n"
                "Lee el HISTORIAL y detecta el último procedimiento o tema de\n"
                "interés del paciente. Saluda y RETOMA ese tema:\n"
                "  '¡Hola [nombre]! 💙 Qué bueno que volviste 😊\n"
                "   La última vez hablamos sobre [procedimiento/tema].\n"
                "   ¿Sigues interesad@ en eso o tienes alguna nueva consulta? 💙'\n"
                "Si NO puedes detectar el tema en el historial, usa:\n"
                "  '¡Hola [nombre]! 💙 Qué bueno que volviste 😊\n"
                "   ¿En qué puedo ayudarte hoy?'\n"
                "→ NO repitas la bienvenida completa. Usa el nombre si lo conoces."
            )
            _is_first_time = False
            print("[CX] lead no registrado regresa (>4h) — retomar tema del historial", flush=True)

        # ── MODO APOYO (4-dic, Dr.): la coordinadora ya la atiende; el bot solo responde la pregunta ──
        if getattr(self, '_modo_apoyo', False):
            _coord = (getattr(self, '_coord_nombre', '') or '').strip()
            _quien = _coord or 'tu coordinadora'
            # (14-dic, Dr.) Caso 310 384 9343: en MedFiles seguía «Sin nombre» y el bot le dijo que la coordinadora «ya tiene tus datos».
            # Si MedFiles no tiene su nombre, no se afirma eso y se le pide solo el nombre (lo demás lo pide la coordinadora).
            _nom_mf = (getattr(self, '_nombre_mf', '') or '').strip()
            _sin_nombre = not _nom_mf or re.fullmatch(r'(?i)sin(\s*nombre)?', _nom_mf) is not None or not any(c.isalpha() for c in _nom_mf)
            paciente_ctx += (
                "\n\n[SISTEMA — MODO APOYO: LA COORDINADORA YA ATIENDE A ESTA PACIENTE]\n"
                + (f"{_coord or 'Su coordinadora de cirugía plástica'} ya está hablando con ella, pero TODAVÍA NO TENEMOS SU NOMBRE.\n"
                   "→ NUNCA digas que la coordinadora «ya tiene tus datos». Al final de tu respuesta pídele SOLO su nombre, en una frase "
                   f"(ej.: «¿Me regalas tu nombre para pasárselo a {_quien}? 😊»). No pidas correo, ciudad ni otros datos.\n"
                   "→ NO des bienvenida, NO muestres el menú de opciones (1 o 2), "
                   if _sin_nombre else
                   f"{_coord or 'Su coordinadora de cirugía plástica'} ya está hablando con ella y tiene sus datos.\n"
                   "→ NO des bienvenida, NO muestres el menú de opciones (1 o 2), NO pidas nombre, correo ni ningún dato, ")
                + "NO emitas <<<NOTIFY>>> ni invites a la asesoría o a la valoración.\n"
                f"→ Tú eres el asistente virtual, NO eres {_coord or 'la coordinadora'}: nunca escribas «Soy {_coord or 'Paula'}», "
                "no hables en primera persona como ella ni repitas sus mensajes. Si la paciente le está respondiendo a ella "
                f"(un «sí», una hora, un dato que ella le pidió), dile que {_quien} lo recibe y le escribe.\n"
                "→ Responde SOLO lo que pregunta, corto (2 a 4 frases), cálido y claro.\n"
                + (f"→ Empieza con: «Le aviso a {_quien} para que te escriba 💙 Mientras tanto te cuento…» y luego responde.\n"
                   if getattr(self, '_apoyo_cron', False) else
                   f"→ Si pide algo que solo resuelve la coordinadora (fecha, precio final, pagos), dile que {_quien} se lo confirma.\n")
                + "→ Si no hay ninguna pregunta (solo saluda o agradece), contesta en una frase."
                + ("\n→ NO saludes ni digas que le avisas a la coordinadora: eso ya va antes de tu respuesta. Ve directo a responder."
                   if getattr(self, '_saludo_conocida', '') else '')
            )
            _hist_mf = self._resumen_hist_mf()
            if _hist_mf:
                paciente_ctx += "\n\n[LO ÚLTIMO QUE SE HABLÓ CON ELLA EN MEDFILES (equipo y bot)]\n" + _hist_mf
            _is_first_time = False

        # ── PACIENTE RECURRENTE CON ASESORA ASIGNADA (>4h) — LEGACY CRM ──
        if _LEGACY_CRM and es_regreso:
            _lead_crm = self._check_lead_crm(sender_id)
            _asesora_lead = ((_lead_crm or {}).get('asesora_asignada') or '').strip().lower()
            if _lead_crm and _asesora_lead:
                _nombre_l = (_lead_crm.get('nombre') or (paciente.get('nombre') if paciente else '')) or ''
                if not _nombre_l or not any(c.isalpha() for c in _nombre_l):
                    _nombre_l = ''
                _proc_l   = _lead_crm.get('procedimiento_interes') or '—'
                _etapa_l  = _lead_crm.get('etapa') or 'lead'
                _asesora_label = ASESORA_LABEL.get(_asesora_lead, _asesora_lead.capitalize())
                # Notificar al staff UNA vez (la asesora queda enterada del regreso).
                if not self._already_notified_cx(sender_id, canal):
                    notify_msg = (
                        "🔄 PACIENTE RECURRENTE\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"👤 {_nombre_l or '—'}\n"
                        f"📱 Tel: {sender_id}\n"
                        f"💉 Servicio: {_proc_l}\n"
                        f"📊 Etapa: {_etapa_l}\n"
                        f"👩 Coordinadora: {_asesora_label}\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "Paciente regresa — tiene coordinadora asignada 💙"
                    )
                    _asesora_phone = os.environ.get(ASESORA_ENV.get(_asesora_lead, ''), '').strip()
                    sharon = os.environ.get('DRA_SHARON', '').strip()
                    admin  = os.environ.get('ADMIN_CX', '').strip()
                    drgio  = os.environ.get('DRGIO_TEL', '573181800131').strip()
                    self._aviso_equipo([_asesora_phone, sharon, admin, drgio], notify_msg, 'recurrente notify')
                    self._save_message(sender_id, sender_name,
                                       "<<<NOTIFY>>>tipo: recurrente<<<END>>>",
                                       'saliente', 'bot', canal=canal)
                    print(f"[CX] PACIENTE RECURRENTE NOTIFY enviado", flush=True)
                else:
                    print(f"[CX] PACIENTE RECURRENTE — ya notificado <24h, skip", flush=True)
                # NO cortar: el bot retoma la conversación normalmente mientras
                # la asesora responde (ya fue notificada arriba).
                paciente_ctx += (
                    "\n\n[SISTEMA — LEAD CON COORDINADORA ASIGNADA]\n"
                    f"Su coordinadora ({_asesora_label}) YA fue notificada de su regreso.\n"
                    "Retoma la conversación normalmente y sigue ayudando al\n"
                    "paciente (resuelve dudas, retoma su tema de interés). Puedes\n"
                    "mencionar que su coordinadora de cirugía plástica ya está al tanto y le escribirá pronto,\n"
                    "pero NO cierres la conversación ni te limites a 'te contactará'."
                )

        # ── BUG 1: saludo genérico con historial existente <4h ──────────
        _low_in = (_s_in or '').lower().rstrip('.!?¿,. ')
        _greetings = {'hola','holi','holiwi','holaa','holaaa','hi','hey',
                      'buenas','buen dia','buen día','buenos dias','buenos días',
                      'buenas tardes','buenas noches','que tal','qué tal',
                      'saludos','ola'}
        if history and not es_regreso and _low_in in _greetings:
            # BUG A fix: cargar paciente aquí si no se cargó arriba.
            if paciente is None:
                paciente = self._check_paciente_recurrente(sender_id)
            _nombre_p = (paciente.get('nombre') if paciente else '') or ''
            if not _nombre_p or not any(c.isalpha() for c in _nombre_p):
                _nombre_p = ''
            _ya_lead = any(m.get('role') == 'assistant' and isinstance(m.get('content'), str)
                           and '<<<NOTIFY>>>' in m['content'] and 'urgencia' not in m['content'].lower() and 'otro_tema' not in m['content'].lower()
                           for m in history)
            # Retoma la conversación (procedimiento del que hablaron, datos pendientes o ya dados)
            try:
                reply = aplicar_paso('', decidir_paso(history, _s_in or text), history, text)
            except Exception as _e:
                print(f"[CX] regreso err: {_e}", flush=True)
                reply = ''
            if not reply:
                reply = "¡Hola de nuevo! 💙\n¿En qué más te puedo ayudar? 😊"
            self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
            if send:
                client = self.instagram if canal.startswith('instagram') else self.whapi
                try: client.send_text(sender_id, reply)
                except Exception as e: print(f"[CX] greeting reply err: {e}", flush=True)
            self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
            print(f"[CX] BUG1 — saludo corto (history existe, <4h)", flush=True)
            return reply

        # ── BUG 2: bot pidió nombre y paciente respondió solo emojis ────
        if _s_in and _is_emoji_only_cx(_s_in):
            _last_bot = ''
            for _m in reversed(history):
                if _m.get('role') == 'assistant':
                    _last_bot = (_m.get('content') or '').lower()
                    break
            if 'nombre' in _last_bot and ('?' in _last_bot or 'cuál' in _last_bot or 'cual' in _last_bot or 'cómo' in _last_bot or 'como te llamas' in _last_bot):
                reply = "¡Gracias! 💙\n¿Me puedes decir tu nombre? 😊"
                self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)
                if send:
                    client = self.instagram if canal.startswith('instagram') else self.whapi
                    try: client.send_text(sender_id, reply)
                    except Exception as e: print(f"[CX] name re-ask err: {e}", flush=True)
                self._save_message(sender_id, sender_name, reply, 'saliente', 'bot', canal=canal)
                print(f"[CX] BUG2 — emoji como nombre, re-preguntando", flush=True)
                return reply
            print(f"[CX] emoji-only {text!r} → tratando como 'Sí'", flush=True)
            text = 'Sí'

        # Siempre expone el sender_id en el prefijo para que Claude lo use en NOTIFY.
        # Formato: [sender_id|sender_name] si hay nombre, [sender_id] si no.
        # En Instagram el sender_id es un IGSID (no teléfono) → el bot debe pedir tel.
        # (23-nov, Dr.) El nombre del perfil solo va si parece un nombre real; si no («M E LI SA», «🥰», un usuario),
        # la IA no lo adivina ni la llama por él: le pregunta el nombre.
        _np = _nombre_promo(sender_name or '')
        _perfil_ok = _np[0] if _np and all(len(w) >= 2 for w in _np[0].split()) else ''
        if _perfil_ok:
            user_content = f"[{sender_id}|{_perfil_ok}]: {text}"
        else:
            user_content = f"[{sender_id}]: {text}"
        if getattr(self, '_apoyo_cron', False) and history and history[-1].get('role') == 'user':
            _pref = user_content[:user_content.index(']:') + 2] if ']:' in user_content else ''
            if isinstance(history[-1].get('content'), str):
                history[-1]['content'] = f"{_pref} {history[-1]['content']}".strip()
        else:
            history.append({'role': 'user', 'content': user_content})

        self._save_message(sender_id, sender_name, text, 'entrante', 'paciente', canal=canal)

        # Mensajes seguidos ("Hola" + "quiero info" en segundos): se espera un momento y responde
        # SOLO el último, con todo el historial (antes salían dos bienvenidas o respuestas repetidas).
        # (8-dic, Dr.: «está como loco contestando») En Instagram también: quien manda 5 mensajes seguidos recibe UNA respuesta
        if (send or self._es_canal_instagram(canal)) and not getattr(self, '_apoyo_cron', False):
            time.sleep(_espera_fragmento(text))
            if self._hay_entrante_mas_nuevo(sender_id, canal, text):
                print(f"[CX] {sender_id}: llegó otro mensaje después de este — responde ese", flush=True)
                return ''
            _prefijo = user_content[:user_content.index(']:') + 2] if ']:' in user_content else ''
            history = self._load_history(sender_id, canal=canal)
            if history and history[-1]['role'] == 'user':
                history[-1]['content'] = f"{_prefijo} {history[-1]['content']}".strip()
            else:
                history.append({'role': 'user', 'content': user_content})
            # (4-dic, caso Yuli) Siguió escribiendo justo después de la respuesta anterior («Si e tenido una» → respuesta →
            # «Y los tengo caídos»): se contesta SOLO lo nuevo, corto, sin repetir ni volver a invitar.
            self._continuacion = self._es_continuacion(sender_id, canal)
            if self._continuacion and history and history[-1]['role'] == 'user':
                print(f"[CX] {sender_id}: continuación de su mensaje anterior — respuesta corta", flush=True)
                history[-1]['content'] += ("\n\n(Nota interna, no la repitas: la paciente siguió escribiendo justo después de tu "
                                           "respuesta anterior. Responde SOLO lo nuevo de este mensaje en 1 o 2 frases, sin repetir "
                                           "lo que ya dijiste y sin volver a invitar a la asesoría o a la valoración.)")

        # (6-dic, caso Olaris: el audio dijo «Laris» y se transcribió «Rodrigo»; «tengo la piel floja» salió «El tiempo va»)
        if getattr(self, '_vino_audio', False) and history and history[-1].get('role') == 'user' \
                and isinstance(history[-1].get('content'), str):
            history[-1]['content'] += ("\n\n(Nota interna, no la repitas: este mensaje es la transcripción automática de una nota "
                                       "de voz y puede traer palabras o nombres mal entendidos. NO llames a la persona por un nombre "
                                       "que salga de un audio. Si en este audio dice cómo se llama, respóndele lo que preguntó y "
                                       "pídele en una frase corta que te escriba su nombre para anotarlo bien (ej. «¿Me escribes tu "
                                       "nombre para anotarlo bien? 😊»), solo si aún no lo ha escrito. Si lo transcrito no tiene sentido con lo que venían hablando o con tu "
                                       "última pregunta, NO supongas: dile con amabilidad que no le entendiste bien el audio y pídele "
                                       "que te lo repita o te lo escriba.)")

        if history and history[-1].get('role') == 'user' and isinstance(history[-1].get('content'), str) and any(
                m.get('role') == 'assistant' and isinstance(m.get('content'), str) and '<<<NOTIFY>>>' in m['content'] for m in history[:-1]):
            history[-1]['content'] += ("\n\n(Nota interna, no la repitas: esta persona YA dejó sus datos y ya tiene coordinadora asignada. "
                                       "No le vuelvas a ofrecer la asesoría ni la valoración, ni el menú 1 o 2, ni le pidas datos. "
                                       "Si pregunta qué más debe hacer: no tiene que hacer nada más, su coordinadora le escribe por aquí "
                                       "y le explica todo. Contesta corto y sin repetir frases que ya le dijiste.)")

        # Guardar / actualizar paciente. nombre se extrae de la conversación
        # cuando el bot acaba de pedirlo; sender_name (WhatsApp profile) solo
        # se usa como fallback y descartado si es emoji / sin letras.
        _email_m = re.search(
            r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', text)
        _nombre_real = ((None if getattr(self, '_vino_audio', False) else self._extract_name_from_turn(history, text))
                        or self._safe_sender_name(sender_name))
        # Sexo: detectado de la conversación, o el ya guardado del paciente.
        _sexo = self._detect_sexo(history, text)
        if not _sexo and paciente:
            _sexo = (paciente.get('sexo') or '').strip().lower() or ''
        self._upsert_paciente(
            sender_id, nombre=_nombre_real,
            email=_email_m.group(0) if _email_m else None,
            canal=canal, servicio='Cirugía Plástica',
            sexo=_sexo or None)

        # ── Anamnesis condicionada por sexo ──────────────────────────────
        # Si sabemos que el paciente es HOMBRE, instruir al modelo a NO
        # preguntar "¿Has tenido hijos?" ni asumir embarazo/cesáreas, y a
        # usar el árbol de preguntas adecuado para hombres.
        if _sexo == 'hombre':
            paciente_ctx += (
                "\n\n[SISTEMA — SEXO DEL PACIENTE: HOMBRE]\n"
                "El paciente es HOMBRE: usa 'listo', 'bienvenido'. NO asumas "
                "embarazos, cesáreas ni lactancia al explicar procedimientos."
            )
            print("[CX] paciente HOMBRE", flush=True)
        elif _sexo == 'mujer':
            paciente_ctx += (
                "\n\n[SISTEMA — SEXO DEL PACIENTE: MUJER]\n"
                "La paciente es MUJER: usa 'lista', 'bienvenida'."
            )

        # ── Canal Instagram: el sender_id NO es teléfono ────────────────
        if self._es_canal_instagram(canal):
            paciente_ctx += (
                "\n\n[SISTEMA — CANAL " + _NOMBRE_RED.get(getattr(self, '_red', 'instagram'), 'Instagram').upper() + "]\n"
                "El número del prefijo es un ID de " + _NOMBRE_RED.get(getattr(self, '_red', 'instagram'), 'Instagram') + ", NO un teléfono. "
                "Al pedir los datos (opción 1 o 2) pide también su número de "
                "WhatsApp para que la coordinadora lo contacte, y ponlo en 'telefono' "
                "del NOTIFY. Aquí sí puedes decir 'WhatsApp' para pedir el número."
            )

        # ── Lead ya enviado a la asesora (NOTIFY previo en el historial) ──
        if any(m.get('role') == 'assistant' and isinstance(m.get('content'), str)
               and '<<<NOTIFY>>>' in m['content'] and 'urgencia' not in m['content'].lower() and 'otro_tema' not in m['content'].lower()
               for m in history[:-1]):
            paciente_ctx += (
                "\n\n[SISTEMA — LEAD YA ENVIADO A LA COORDINADORA]\n"
                "Este paciente YA dejó sus datos y la coordinadora los tiene. NO "
                "vuelvas a pedir datos ni emitas <<<NOTIFY>>>. Responde: "
                "'¡Hola, [nombre]! 💙 Nuestra coordinadora de cirugía plástica ya tiene tus datos y te "
                "escribirá muy pronto 😊' y resuelve dudas cortas si las tiene."
            )

        # ── PASO C/D: forzar check_slots_cx para evitar alucinación ──────────
        # Claude tiende a inventar slots en lugar de llamar al tool.
        # Detectamos los pasos de agendamiento en Python y forzamos la llamada.
        _forced_slots = None  # se pasa a _call_claude para que genere <<<SLOTS>>>

        def _inject_tool_result(h, tool_name, tool_input, result):
            """Inyecta un exchange tool_use/tool_result al final de h."""
            _tid = f'forced_{tool_name}_{len(h)}'
            h.append({'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': _tid, 'name': tool_name, 'input': tool_input}
            ]})
            h.append({'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': _tid,
                 'content': json.dumps(result, ensure_ascii=False)}
            ]})

        _user_lower = text.strip().lower()
        _last_bot = ''
        for _m in reversed(history[:-1]):
            if _m['role'] == 'assistant':
                _c = _m.get('content', '')
                if isinstance(_c, str):
                    _last_bot = _c
                break

        # ── PASO C: usuario da email → forzar check_slots_cx sin dia (elegir_dia)
        # NOTA: 'no tengo correo' YA NO se trata como has_email — ahora
        # Claude debe seguir el flujo "Sin correo no puedo agendarte" del
        # CX_SYSTEM y ofrecer 2 alternativas (seguir por chat / asesora).
        _EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')
        _asking_email = ('correo' in _last_bot.lower() or 'email' in _last_bot.lower() or
                         'gmail' in _last_bot.lower() or 'mail' in _last_bot.lower())
        _has_email = bool(_EMAIL_RE.search(text))
        if False and _has_email and _asking_email:  # PREDIAG sin agenda — atajo DESACTIVADO
            _asesora_slug, _, _ = self._next_asesora('cirugia_prediag')  # peek siguiente (no persiste)
            print(f"[CX] PASO C detectado → force check_slots_cx (elegir_dia) asesora={_asesora_slug!r}", flush=True)
            _dias_result = self._check_slots_cx(asesora=_asesora_slug, sender_id=sender_id, preferencia='proximo')
            if isinstance(_dias_result, dict) and _dias_result.get('paso') == 'elegir_dia':
                _inject_tool_result(
                    history, 'check_slots_cx',
                    {'preferencia': 'proximo', 'sender_id': sender_id},
                    _dias_result
                )
                print(f"[CX] PASO C: inyectados días reales asesora={_asesora_slug!r}", flush=True)

        # ── PASO D: usuario elige jornada → forzar check_slots_cx con dia+jornada
        _JORNADA_WORDS = {'manana', 'mañana', 'tarde', 'morning', 'afternoon'}
        if False and _user_lower in _JORNADA_WORDS:  # PREDIAG sin agenda — atajo DESACTIVADO
            _jornada = 'tarde' if 'tarde' in _user_lower else 'manana'
            _asking_jornada = (('mañana' in _last_bot or 'tarde' in _last_bot) and
                               ('☀️' in _last_bot or '🌙' in _last_bot))
            if _asking_jornada:
                # Extraer dia del historial (buscar en mensajes del usuario)
                _dia = ''
                _dia_words = ['lunes','martes','miercoles','miércoles','jueves','viernes','sabado','sábado']
                for _m in reversed(history[:-1]):
                    if _dia:
                        break
                    if _m['role'] == 'user':
                        _c = _m.get('content','')
                        for _dw in _dia_words:
                            if _dw in _c.lower():
                                _match = re.search(rf'({_dw}[a-záéíóú]*\s+\d+)', _c.lower())
                                if _match:
                                    _dia = _match.group(1)
                                    break
                # Asesora: usar la que está actualmente asignada (sin avanzar)
                _asesora_d = self._next_asesora('cirugia_prediag')[0] or ''
                if _dia and _asesora_d:
                    print(f"[CX] PASO D detectado → force check_slots_cx dia={_dia!r} jornada={_jornada!r} asesora={_asesora_d!r}", flush=True)
                    _slots_result = self._check_slots_cx(
                        asesora=_asesora_d, sender_id=sender_id,
                        preferencia='proximo', dia=_dia, jornada=_jornada
                    )
                    _slots = _slots_result.get('slots', []) if isinstance(_slots_result, dict) else []
                    if _slots:
                        _inject_tool_result(
                            history, 'check_slots_cx',
                            {'preferencia': 'proximo', 'sender_id': sender_id, 'dia': _dia, 'jornada': _jornada},
                            _slots_result
                        )
                        _forced_slots = _slots
                        print(f"[CX] PASO D: inyectados {len(_slots)} slots reales en historial", flush=True)
                    else:
                        print(f"[CX] PASO D: n8n devolvió slots vacíos para {_asesora_d!r} {_dia!r} {_jornada!r}", flush=True)

        # ── PASO E: forzar create_event_cx cuando el paciente elige slot ──
        # Buscar último mensaje del bot que contenga <<<SLOTS>>>
        _slots_in_hist = ''
        for _m in reversed(history[:-1]):
            if _m.get('role') == 'assistant':
                _c = _m.get('content', '')
                if isinstance(_c, str) and '<<<SLOTS>>>' in _c:
                    _slots_in_hist = _c
                    break
        if False and _slots_in_hist and not _forced_slots:  # sin agenda — DESACTIVADO
            _slots_dict = {}
            for _ln in _slots_in_hist.splitlines():
                _mm = re.match(r'slot_(\d+):\s*(\{.*\})', _ln.strip())
                if _mm:
                    try:
                        _slots_dict[int(_mm.group(1))] = json.loads(_mm.group(2))
                    except Exception:
                        pass
            _chosen_n = None
            _num_clean = _user_lower.rstrip('.!,').replace('️⃣', '').strip()
            _word_map = {'uno': 1, 'dos': 2, 'tres': 3, 'cuatro': 4, 'cinco': 5,
                         '1': 1, '2': 2, '3': 3, '4': 4, '5': 5}
            if _num_clean in _word_map:
                _chosen_n = _word_map[_num_clean]
            else:
                for _k, _s in _slots_dict.items():
                    _lbl = (_s.get('slot_label') or _s.get('label') or '').lower()
                    if _lbl and _num_clean and _num_clean in _lbl:
                        _chosen_n = _k
                        break
                # Fallback: el paciente escribió una hora como "4 pm",
                # "4:00 pm", "4:30", "16:00". Detectarla y comparar con
                # los labels de los slots ("Lunes 25 may · 4:00 PM").
                if _chosen_n is None:
                    _time_m = re.match(
                        r'^(?:a\s+las\s+)?(\d{1,2})(?::(\d{2}))?\s*'
                        r'(a\.?m\.?|p\.?m\.?|am|pm)?\.?$',
                        _num_clean)
                    if _time_m:
                        _h = int(_time_m.group(1))
                        _mm = _time_m.group(2)
                        _ap = (_time_m.group(3) or '').replace('.', '').lower()
                        # 24h → 12h si aplica
                        if _h > 12 and not _ap:
                            _ap, _h = 'pm', _h - 12
                        _needle = f"{_h}:{_mm}" if _mm else f"{_h}:"
                        for _k, _s in _slots_dict.items():
                            _lbl = (_s.get('slot_label') or _s.get('label') or '').lower()
                            if _needle not in _lbl:
                                continue
                            if _ap:
                                _ap_norm = 'am' if _ap.startswith('a') else 'pm'
                                if _ap_norm not in _lbl:
                                    continue
                            _chosen_n = _k
                            print(f"[CX] PASO E: match hora {_num_clean!r} → slot {_k} ({_lbl!r})", flush=True)
                            break
            if _chosen_n and _chosen_n in _slots_dict:
                _slot = _slots_dict[_chosen_n]
                _hist_text = ' '.join(
                    m.get('content', '') if isinstance(m.get('content'), str) else ''
                    for m in history)
                _email_m = re.search(
                    r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}',
                    _hist_text)
                _email_p = _email_m.group(0) if _email_m else ''
                _asesora_slot = _slot.get('esteticista') or _slot.get('asesora') or ''
                print(f"[CX] PASO E detectado → force create_event_cx "
                      f"slot={_chosen_n} asesora={_asesora_slot!r} "
                      f"iso_start={_slot.get('iso_start','')!r}", flush=True)
                _ce_result = self._create_event_cx(
                    asesora=_asesora_slot,
                    slot_id=str(_chosen_n),
                    slot_label=_slot.get('slot_label') or _slot.get('label') or '',
                    iso_start=_slot.get('iso_start', ''),
                    iso_end=_slot.get('iso_end', ''),
                    sender_id=sender_id,
                    sender_name=sender_name or '',
                    correo_paciente=_email_p,
                )
                _inject_tool_result(
                    history, 'create_event_cx',
                    {'slot_id': str(_chosen_n),
                     'iso_start': _slot.get('iso_start', ''),
                     'iso_end': _slot.get('iso_end', ''),
                     'asesora': _asesora_slot,
                     'correo_paciente': _email_p},
                    _ce_result,
                )
                _ml = _ce_result.get('meet_link', '') if isinstance(_ce_result, dict) else ''
                print(f"[CX] PASO E: inyectado tool_result de create_event_cx "
                      f"meet_link={_ml!r}", flush=True)

        # ── FIX 2: si el paciente eligió prediagnóstico pero NO ha dado
        # correo, forzar que el bot lo pida ANTES de mostrar días/slots. ──
        _hist_str = ' '.join(
            m.get('content', '') if isinstance(m.get('content'), str) else ''
            for m in history)
        _has_prediag_intent = bool(re.search(
            r'prediagn[oó]stico\s*(gratuito|gratis)?', _hist_str, re.IGNORECASE))
        _has_email_in_hist = bool(re.search(
            r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', _hist_str))
        if False:  # FIX 2 neutralizado — nuevo flujo califica presupuesto (no pide correo)
            paciente_ctx += (
                "\n\n[SISTEMA — REGLA RUNTIME]:\n"
                "El paciente eligió el prediagnóstico GRATUITO pero "
                "todavía NO ha dado su correo electrónico. ANTES de "
                "mostrar días, llamar check_slots_cx o anunciar "
                "horarios, pregunta SIEMPRE primero con este texto:\n"
                "'¡Perfecto! 💙 Antes de mostrarte los horarios "
                "disponibles, ¿cuál es tu correo electrónico para "
                "enviarte la confirmación y el link de tu "
                "videollamada? 📧 (Escribe tu correo o no tengo)'\n"
                "NO muestres días sin el correo."
            )
            print("[CX] FIX2 — sin correo aún, inyectada instrucción "
                  "para pedirlo antes de slots", flush=True)

        # ── STATE MACHINE — esperando_eleccion (valoración con Dr. Gio) ──
        # Si la conversación indica que el paciente eligió valoración
        # (opciones 1/2 con precio en CALIENTE/URGENTE o 2/3 en TIBIO),
        # Python genera el cierre + NOTIFY tipo=valoracion directamente
        # sin invocar a Claude.
        # DESACTIVADO en el flujo nuevo: la valoración también pide nombre,
        # ciudad, correo y modalidad antes del cierre (lo maneja el prompt).
        _bypass_text = None
        if _bypass_text is not None:
            print("[CX] state=esperando_eleccion (valoracion) — "
                  "bypass aplicado", flush=True)
            return _bypass_text

        # ── CONTROL DE PASOS: el código decide el paso y le dice a la IA qué escribir ──
        try:
            _paso = decidir_paso(history, text)
        except Exception as _e:
            print(f"[CX] decidir_paso err: {_e}", flush=True)
            _paso = {'paso': 'libre'}
        _paso['instagram'] = self._es_canal_instagram(canal)
        print(f"[CX] paso={_paso}", flush=True)
        paciente_ctx += instruccion_paso(_paso)
        # (4-dic, Dr.) Pregunta por ir pagando / abonar → plan «Planifica tu cirugía» (no en la promo de 10 cupos)
        if _RE_ABONAR.search(_sin_tildes(text or '')):
            if _promo_de_historial(history) is not None:
                paciente_ctx += ("\n\n[Pregunta si puede IR PAGANDO / ABONAR. Está en la PROMO de los 10 cupos: dile con "
                                 "cariño que el *precio especial de los 10 cupos* es para operarse ya, por eso no aplica el plan "
                                 "de abonos; que sí puede *financiarla con Finanmed* (sujeto a estudio de crédito) y que su "
                                 "coordinadora le explica las formas de pago. Y que si prefiere operarse más adelante, existe el "
                                 "plan *Planifica tu cirugía* para ir abonando, con el precio normal. Corto.]")
            else:
                paciente_ctx += ("\n\n[Pregunta si puede IR PAGANDO / ABONAR: dile «¡Claro que sí! 💙» y explícale el plan "
                                 "*Planifica tu cirugía*: separa su fecha y va *abonando a su ritmo* hasta antes de su cirugía, "
                                 "sin créditos ni estudios 🙌 Aplican términos y condiciones, que su coordinadora de cirugía "
                                 "plástica le explica en su *asesoría virtual gratuita* 💻. Menciona también que puede "
                                 "*financiar con Finanmed* (créditos de 24 a 72 meses, sujetos a estudio). No inventes montos, "
                                 "abono mínimo ni plazos. Corto.]")
            print(f"[CX] {sender_id}: pregunta por abonos → Planifica tu cirugía", flush=True)
        if _paso.get('paso') == 'reclamo' and _paso.get('datos_dados') and not self._es_canal_instagram(canal):
            self._recordar_asesora(sender_id, text)
        elif _paso.get('paso') == 'reclamo':
            # Aún sin datos (o por Instagram): aviso inmediato al Dr. con lo que escribió (28-nov, caso @titinas1111)
            self._aviso_admin("\n".join([
                "⚠️ *Reclamo por " + (_NOMBRE_RED.get(getattr(self, '_red', 'instagram'), 'Instagram') if self._es_canal_instagram(canal) else 'WhatsApp') + "*",
                f"👤 {sender_name or 'Sin nombre'}" + ('' if self._es_canal_instagram(canal) else f" · +{re.sub(r'[^0-9]', '', str(sender_id))}"),
                f"💬 «{(text or '')[:300]}»",
                "El bot le pidió sus datos para buscarla. Revísalo en MedFiles → Chats."]))

        # Idioma de la conversación: lo marca el primer mensaje de la persona y se mantiene,
        # salvo que después escriba claramente en español.
        _textos_usuario = [m.get('content') for m in history if m.get('role') == 'user'
                           and not str(m.get('content', '')).startswith('(El Centro de Atención')] + [text]
        _en_inicio = es_ingles(_textos_usuario[:1]) or es_ingles(_textos_usuario)
        _es_ahora = len(_ES.findall(text or '')) >= 2 and not es_ingles([text])
        self._idioma = 'en' if (_en_inicio and not _es_ahora) else 'es'
        if self._idioma == 'en':
            print(f"[CX] {sender_id}: conversación en INGLÉS", flush=True)
            if send and not self._es_canal_instagram(canal) and sum(1 for m in history if m.get('role') == 'assistant') <= 1:
                self._medfiles_idioma(sender_id, 'en')
            paciente_ctx += ("\n\n[Esta persona escribe en INGLÉS. Responde en ESPAÑOL siguiendo el guion de siempre: "
                             "tu respuesta se traduce automáticamente al inglés antes de enviarla. Entiende lo que escribe en inglés.]")
        full_response = self._call_claude(history, sender_id=sender_id, sender_name=sender_name or '',
                                         forced_slots=_forced_slots, paciente_ctx=paciente_ctx)
        print(f"[CX] Claude len={len(full_response)} preview={full_response[:80]!r}", flush=True)
        # (4-dic, Dr.) No repetir lo mismo: si la IA devolvió casi el mismo mensaje de hace poco, se le pide otro
        try:
            _rep = self._es_repetido(full_response, history)
            if _rep:
                print(f"[CX] {sender_id}: respuesta repetida — se pide otra a la IA", flush=True)
                _ctx2 = paciente_ctx + ("\n\n[MUY IMPORTANTE: tu respuesta anterior a esta persona fue: «" + _rep[:300]
                    + "». NO la repitas ni la parafrasees. Ella no quedó conforme o escribió algo nuevo: lee su último mensaje, "
                    "respóndele exactamente eso con otras palabras, corto y claro. Si dijo «no» o que no entiende, pregúntale "
                    "con amabilidad qué necesita o qué cirugía le interesa. Siempre invita a la *asesoría virtual gratuita* "
                    "o a la *valoración con el Dr. Gio* (presencial o virtual).]")
                _otra = self._call_claude(history, sender_id=sender_id, sender_name=sender_name or '',
                                          forced_slots=_forced_slots, paciente_ctx=_ctx2)
                if _otra and not self._es_repetido(_otra, history):
                    full_response = _otra
        except Exception as _e:
            print(f"[CX] anti-repetición err: {_e}", flush=True)

        # ── Datos pendientes: ya se le pidió UNA vez lo que faltaba → ahora el lead se crea con lo que haya ──
        _forzado = False
        _ult_bot = next((m.get('content') for m in reversed(history or []) if m.get('role') == 'assistant'
                         and isinstance(m.get('content'), str)), '') or ''
        _pend = re.search(r'<<<PENDIENTE>>>(.*?)<<<END_PENDIENTE>>>', _ult_bot, re.S)
        _pend_nombre_ok = True
        if _pend:
            try:
                _fp = self._parse_notify(_pend.group(1)) or {}
                self._validate_notify_fields(_fp, history + [{'role': 'user', 'content': text or ''}], sender_name or '', sender_id)
                _pend_nombre_ok = self._nombre_escrito_ok(_fp.get('nombre'), history, text, _fp.get('ciudad'))
            except Exception:
                _pend_nombre_ok = True
        if _pend and not _pend_nombre_ok:
            # (24-nov, Dr.) Sin nombre real no se crea el lead «con lo que haya»: queda a medias (reporte diario)
            print(f"[CX] {sender_id}: datos pendientes sin nombre real — no se crea el lead", flush=True)
        elif _pend and '<<<NOTIFY>>>' not in full_response and '<<<BLOQUEAR>>>' not in full_response:
            full_response = full_response.rstrip() + '\n\n<<<NOTIFY>>>' + _pend.group(1) + '<<<END>>>'
            _forzado = True
            print(f"[CX] {sender_id}: datos pendientes — se crea el lead con lo que haya", flush=True)
        elif (not _pend and re.search(r'nombre completo', _ult_bot, re.I) and '<<<NOTIFY>>>' not in full_response   # (25-nov) también el rescate («tu *nombre completo*»)
              and '<<<BLOQUEAR>>>' not in full_response and '?' not in (text or '') and self._trae_datos(text)):
            # Respondió al pedido de datos (aunque sea a medias) y la IA no armó el lead: se arma aquí con lo que se sabe;
            # abajo se pide lo que falte (una vez) o se crea el lead si ya está completo
            _c = self._campos_desde_pedido(history, _ult_bot, sender_name or '')
            full_response = full_response.rstrip() + '\n\n<<<NOTIFY>>>\n' + '\n'.join(f"{k}: {v}" for k, v in _c.items()) + '\n<<<END>>>'
            print(f"[CX] {sender_id}: respondió al pedido de datos — lista de chequeo {_c}", flush=True)

        # ── INTERCEPTAR <<<BLOQUEAR>>>: spam/abuso detectado por Claude ──
        if '<<<BLOQUEAR>>>' in full_response:
            print(f"[CX] <<<BLOQUEAR>>> detectado para {sender_id} — despedida + bloqueo 24h", flush=True)
            despedida = (
                "Gracias por escribirnos 💙\n"
                "En este espacio solo podemos ayudarte con temas "
                "relacionados con nuestros servicios médicos y estéticos.\n\n"
                "Si en algún momento deseas información sobre nuestros "
                "tratamientos, con gusto te atendemos 😊\n\n"
                "¡Que tengas un excelente día!\n"
                "Centro de Atención del Dr. Giovanni Fuentes"
            )
            if send:
                client = self.instagram if canal.startswith('instagram') else self.whapi
                try: client.send_text(sender_id, despedida)
                except Exception as e: print(f"[CX] despedida send err: {e}", flush=True)
            self._save_message(sender_id, sender_name, despedida, 'saliente', 'bot', canal=canal)
            self._set_bloqueado(sender_id, razon='Contenido inapropiado/spam', hours=24)
            return despedida

        # NOTIFY block
        notify = None
        match = re.search(r'<<<NOTIFY>>>(.*?)<<<END>>>', full_response, re.DOTALL)
        if match:
            notify = match.group(1).strip()

        # Texto visible al paciente — sin bloque NOTIFY ni <<<SLOTS>>>
        # (<<<SLOTS>>> se queda en full_response que se guarda en Supabase)
        user_facing = re.sub(r'<<<NOTIFY>>>.*?<<<END>>>', '', full_response, flags=re.DOTALL)
        user_facing = re.sub(r'<<<SLOTS>>>.*?<<<END_SLOTS>>>', '', user_facing, flags=re.DOTALL)
        user_facing = re.sub(r'<<<PENDIENTE>>>.*?<<<END_PENDIENTE>>>', '', user_facing, flags=re.DOTALL)
        user_facing = re.sub(r'\n{3,}', '\n\n', user_facing).strip()
        # (14-dic, Dr., caso Eva Fragozo) El bot NUNCA se presenta como una persona del equipo («Soy Paula García, coordinadora…»).
        # Si la IA lo escribió (copiando lo último que le mandó la coordinadora), se quita esa presentación.
        user_facing = _quitar_suplantacion(user_facing)
        _en = False   # el guion se arma en español; si la persona escribe en inglés se traduce al final (misma estructura)
        _ingles = getattr(self, '_idioma', 'es') == 'en'
        # Número oculto por WhatsApp (LID) y aún no lo sabemos: el pedido de datos también pide el celular
        _pedir_cel = bool(getattr(self, '_es_lid', False) and not self._numero_lid(history, text)) \
            or (self._es_canal_instagram(canal) and not self._tel_escrito(history, text))
        if getattr(self, '_modo_apoyo', False):
            # (8-dic) Ya la conocemos: nada de bienvenida de primer contacto (antes tapaba la respuesta, caso Daniris)
            user_facing = ajustar_respuesta_cx(user_facing, (history or []) + [{'role': 'assistant', 'content': '.'}], text,
                                               pedir_celular=_pedir_cel)
        else:
            user_facing = ajustar_respuesta_cx(user_facing, history, text, pedir_celular=_pedir_cel)
        if not match and not _en and not getattr(self, '_modo_apoyo', False):
            try:
                user_facing = aplicar_paso(user_facing, _paso, history, text)
                if _paso.get('paso') == 'post_elige':
                    self._cambio_opcion(sender_id, history, text, canal)
            except Exception as _e:
                print(f"[CX] aplicar_paso err: {_e}", flush=True)
        # (6-dic, Dr.) Respuestas fijas para los dos casos de hoy (sin menú «1 o 2», que ya no aplica)
        _t_limpio = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or '').strip()
        _previos_txt = '\n'.join(m.get('content') or '' for m in (history or [])
                                 if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
        _np_perfil = (self._safe_sender_name(sender_name) or '').strip()
        _nom_perfil = _np_perfil.split()[0].capitalize() if _np_perfil and _np_perfil.split()[0].isalpha() else ''
        if not match and not _ingles and user_facing:
            # Caso @aycardis: ya escogió y se le pidieron los datos; escribe algo sin datos («Aaaas», «ok», «gracias»):
            # se le recuerda SOLO lo obligatorio (nombre, y celular si el número está oculto). Sin ciudad, sin menú.
            if isinstance(_paso, dict) and _paso.get('paso') == 'datos' and '?' not in _t_limpio \
                    and not re.search(r'\d{7,}|@', _t_limpio) \
                    and (len(_t_limpio.split()) <= 1 or RE_SOLO_CORTESIA.fullmatch(_t_limpio)
                         or re.fullmatch(r'(ok(ey)?|bueno|listo|dale|s[ií]|ya|aj[aá]|claro)\W*', _t_limpio, re.I)):
                _ult_d = next((m.get('content') or '' for m in reversed(history or []) if m.get('role') == 'assistant'
                               and isinstance(m.get('content'), str) and re.search(r'nombre completo', m.get('content') or '', re.I)), '')
                _m_que = re.search(r'agendar tu \*?(asesor|valoraci)', _ult_d, re.I)
                _que = ('tu *asesoría virtual gratuita*' if (_m_que and _m_que.group(1).lower().startswith('asesor'))
                        else 'tu *valoración con el Dr. Gio*' if _m_que else 'tu cita')
                user_facing = (f"¡Hola{', ' + _nom_perfil if _nom_perfil else ''}! 💙 Para que nuestra coordinadora de cirugía plástica "
                               f"te agende {_que}, solo me falta:\n👤 Tu *nombre completo*" + ("\n📱 Tu número de *celular*" if _pedir_cel else ''))
                print(f"[CX] {sender_id}: pidió datos y no los trae — recordatorio corto", flush=True)
            # Caso Saris: «creo que valoraré el precio», «lo voy a pensar» → despedida cálida una vez (no se le insiste)
            elif RE_LO_PIENSA.search(_t_limpio) and '?' not in _t_limpio and 'Cuando estés lista, escríbenos' not in _previos_txt \
                    and '<<<NOTIFY' not in _previos_txt:
                user_facing = despedida_lo_piensa(_nom_perfil, _previos_txt)
                print(f"[CX] {sender_id}: se lo va a pensar — despedida", flush=True)
        # Promo 10 cupos sin lead aún: después de responder una duda, en vez del menú "asesoría / valoración"
        # se vuelve a la promo (escoger lipo o mamoplastia, o dejar los datos si ya escogió)
        if not match and _promo_activa():
            _ppx = _promo_de_historial(history)
            # Pidió OTRA cirugía (no lipo ni mamoplastia de aumento): flujo general, sin menú ni mensajes de la promo
            # (Dr., 23-nov: «pidió reducción de senos y le mandó todo lo de la pauta»)
            if _ppx is not None and _promo_otra_cx(history, text):
                _previos_bot = '\n'.join(m.get('content') or '' for m in (history or [])
                                         if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
                _ya_lead_otra = '<<<NOTIFY' in _previos_bot
                # (24-nov) Mandó sus datos (nombre, ciudad, celular o correo) sin haber escogido el paso: se le confirma
                # que los recibimos y se le pide escoger asesoría o valoración (antes se le repetía la nota de los cupos)
                _t_datos = re.sub(r'^\[[^\]]{1,80}\]:\s*', '', text or '').strip()
                _ult_bot = next((m.get('content') or '' for m in reversed(history or [])
                                 if m.get('role') == 'assistant' and isinstance(m.get('content'), str)), '')
                if not _ya_lead_otra and '?' not in _t_datos and not _RE_OTRA_CX.search(_sin_tildes(_t_datos)) and (
                        re.search(r'\d{7,}|@', _t_datos)
                        or (re.search(r'nombre completo', _ult_bot, re.I) and re.fullmatch(r"[A-Za-zÁÉÍÓÚÑáéíóúñü' ,.]{6,80}", _t_datos))) \
                        and len(_t_datos.split()) >= 2:
                    _nom = _t_datos.split()[0].strip(',.').capitalize()
                    from core.pasos_cx import MENU_OPCIONES
                    user_facing = f"¡Gracias, {_nom}! 💙 Ya tengo tus datos ✅\n\n" + MENU_OPCIONES
                # La nota de los cupos va UNA sola vez en la conversación
                elif '10 cupos' not in user_facing and 'son solo para *liposucción* y *mamoplastia de aumento*' not in _previos_bot:
                    _i = min([i for i in (user_facing.find('¿Tienes alguna otra *pregunta o duda*'), user_facing.find('Tu siguiente paso'),
                                          user_facing.find('*¿Cómo te gustaría dar el siguiente paso?*')) if i >= 0] or [-1])
                    _nota = ("💙 Te cuento: los *10 cupos con precio especial* son solo para *liposucción* y *mamoplastia de aumento*. "
                             "Para lo que buscas, tu coordinadora de cirugía plástica te da el valor según tu caso.")
                    user_facing = (user_facing[:_i].rstrip() + "\n\n" + _nota + "\n\n" + user_facing[_i:]).strip() if _i >= 0 else user_facing
                if _ya_lead_otra and 'Respóndeme *1* o *2*' not in user_facing and 'Tu siguiente paso puede ser' not in user_facing:
                    user_facing = re.sub(r'\n*Recuerda que \*?nuestra (?:asesora|coordinadora)[^\n]*?ya tiene tus datos\*?[^\n]*$', '', user_facing.rstrip()).rstrip()
                    user_facing += "\n\n" + CIERRE_PASO_CORTO
                _ppx = None
            _ya_lead = any('<<<NOTIFY' in (m.get('content') or '') for m in (history or [])
                           if m.get('role') == 'assistant' and isinstance(m.get('content'), str))
            # Ya dejó sus datos (24-nov, Dr.): la pauta es la puerta de entrada, no una jaula. Se responde lo que preguntó
            # (antes se cambiaba por la frase fija «Ya tenemos tu solicitud…» y la persona se quedaba sin respuesta) y,
            # como filtro, cada respuesta cierra con el siguiente paso: asesoría virtual o valoración con el Dr.
            if _ppx is not None and _ya_lead:
                if 'Tu siguiente paso puede ser' not in user_facing and not re.search(r'nombre completo', user_facing, re.I):
                    _i = user_facing.find('¿Tienes alguna otra *pregunta o duda*')
                    _base = (user_facing[:_i] if _i >= 0 else user_facing).rstrip()
                    user_facing = (_base + "\n\n" if len(_base) > 15 else '') + \
                        "¿Tienes alguna otra *pregunta o duda* que te pueda resolver antes de dar el siguiente paso? 😊\n\n" + BLOQUE_SIGUIENTE_PASO
            if _ppx is not None and not _ya_lead:
                _i = min([i for i in (user_facing.find('¿Tienes alguna otra *pregunta o duda*'), user_facing.find('*¿Cómo te gustaría dar el siguiente paso?*'),
                                      user_facing.find('¿Cómo te gustaría dar el siguiente paso')) if i >= 0] or [-1])
                _base = (user_facing[:_i] if _i >= 0 else user_facing).rstrip()
                if re.search(r'nombre completo', _base, re.I):
                    _cola = None   # escogió asesoría o valoración: sigue el flujo de siempre (pedido de datos aprobado)
                elif _ppx:
                    _cola = self._promo_pedido_datos(_ppx, False, ventajas=False)
                    # Sin pedidos repetidos o contradictorios de la IA («ahora solo necesito tu ciudad…»): el pedido es uno solo
                    _base = '\n\n'.join(b for b in _base.split('\n\n')
                                          if not re.search(r'necesito|d[eé]jame tus datos|me (falta|faltan)|tu \*?ciudad|nombre completo|apartar tu \*?cupo', b, re.I)).rstrip()
                else:
                    _cola = (_PROMO_PREGUNTA + " (para tu cupo con *precio especial*)\n" + _PROMO_MENU + "\n\n" + _PROMO_ESCRIBE)
                if _cola:
                    user_facing = (_base + "\n\n" + _cola).strip() if len(_base) > 15 else _cola

        # Pauta senos sin escoger aún: después de responder una duda se vuelve al menú de senos
        # (si no, un "2" se tomaría como valoración del menú general)
        if not match and _senos_de_historial(history) == '' and not re.search(r'nombre completo', user_facing, re.I):
            _i = user_facing.find('¿Tienes alguna otra *pregunta o duda*')
            _base = (user_facing[:_i] if _i >= 0 else user_facing).rstrip()
            _menu = SENOS_BIENVENIDA[SENOS_BIENVENIDA.index('¿Qué'):]
            # (14-dic, Dr., caso Carolina Maestre) Preguntó el precio sin escoger todavía: primero se le pregunta CUÁL cirugía;
            # al escoger, se le da el valor «desde» de esa (ver PAUTA SENOS). Antes salía el menú de asesoría/valoración sin valor.
            from core.fichas_cx import pide_precio
            if pide_precio(text) and not re.search(r'desde \*?\$', _base):
                _base = "¡Claro! 💙 El valor depende de la cirugía. Cuéntame cuál te interesa y te digo desde cuánto 😊"
            user_facing = (_base + "\n\n" + _menu).strip() if len(_base) > 15 else _menu

        _pendiente_blk = None
        if match and not _forzado:
            _f0 = self._parse_notify(match.group(1)) or {}
            _int0 = _sin_tildes((_f0.get('interes') or '').strip().lower())
            if _int0.startswith('asesor') or _int0.startswith('valor'):
                _faltan = self._datos_faltantes(_f0, history, text)
                if _faltan:
                    print(f"[CX] {sender_id}: faltan {_faltan} — se piden antes de crear el lead", flush=True)
                    _pendiente_blk = match.group(1)
                    user_facing = self._mensaje_faltan(_f0, _faltan, _int0, history)
                    match = None
                    notify = None

        # Despedida fija cuando deja sus datos (texto aprobado por el Dr.)
        if match:
            try:
                _f = self._parse_notify(match.group(1)) or {}
            except Exception:
                _f = {}
            _int = (_f.get('interes') or '').strip().lower()
            if _int in ('asesoria', 'asesoría', 'valoracion', 'valoración') and _en:
                _nom = ((_f.get('nombre') or '').strip().split() or [''])[0].capitalize()
                _que = ('*free virtual consultation*' if _int.startswith('asesor') else '*consultation with Dr. Gio*')
                user_facing = (f"All set{', ' + _nom if _nom else ''}! 💙 Our patient coordinator will *contact you here* very soon to schedule your {_que} 😊\n\n"
                               "Meanwhile, see *real results and testimonials* from Dr. Gio:\n"
                               "📸 Instagram: *@drgiovannifuentes*\n🌐 Web: *www.drgio440.com*\n\n*You're now part of #LAbelleza440* ✨")
            elif _int in ('asesoria', 'asesoría', 'valoracion', 'valoración'):
                _nom = ((_f.get('nombre') or '').strip().split() or [''])[0].capitalize()
                if _nom.lower() in ('paciente', 'sin', 'usuario', 'cliente'):
                    _nom = ''
                _ciu = (_f.get('ciudad') or '').strip()
                _mod = (_f.get('modalidad') or '').strip().lower()
                _que = ('*asesoría virtual gratuita*' if _int.startswith('asesor')
                        else f"*valoración {_mod + ' ' if _mod in ('presencial', 'virtual') else ''}con el Dr. Gio*")
                user_facing = (f"¡Listo{', ' + _nom if _nom else ''}! 💙 En cuanto nuestra coordinadora de cirugía plástica esté disponible, "
                               f"*te contactará por aquí* para agendar tu {_que} 😊")
                if _ciu and not re.search(r'barranquilla|soledad|puerto colombia|malambo', _ciu, re.I):
                    user_facing += ("\n\nComo nos escribes desde *" + _ciu.title() + "*, te contará también sobre nuestros "
                                    "*planes de turismo médico todo incluido* ✈️")
                _pp = _promo_de_historial(history) if _int.startswith('asesor') else None
                if _pp:
                    user_facing = (f"¡Listo{', ' + _nom if _nom else ''}! 💙 Ya quedó tu solicitud para tu cupo de *{_pp.lower()}* ✅\n\n"
                                   "Una de nuestras coordinadoras de cirugía plástica te va a *llamar a este número* 📞 para revisar si cumples los requisitos "
                                   "para el *precio especial*. Si no alcanzas a contestar, te escribe por aquí 😊")
                user_facing += ("\n\nMientras tanto, conoce *resultados reales y testimonios* del Dr. Gio:\n"
                                "📸 Instagram: *@drgiovannifuentes*\n🌐 Web: *www.drgio440.com*\n\n"
                                "*Ya eres parte de #LAbelleza440* ✨")
                # Lead creado por datos pendientes y la persona hizo una pregunta: se responde y se avisa en una línea
                if _forzado and '?' in (text or ''):
                    from core.pasos_cx import _quitar_cierres
                    _resp_ia = _quitar_cierres(re.sub(r'<<<NOTIFY>>>.*', '', full_response, flags=re.S).strip())
                    if len(_resp_ia) > 20:
                        user_facing = (_resp_ia + "\n\n✅ Ya le pasé tus datos a nuestra coordinadora de cirugía plástica: "
                                       "*te contactará por aquí* muy pronto 😊")

        # FALLBACK: si se emitió un NOTIFY pero el texto visible quedó vacío/corto
        # (Haiku a veces manda solo el bloque NOTIFY), garantizar el cierre al lead.
        if match and len(user_facing) < 20 and _en:
            user_facing = "All set! 💙 Our patient coordinator will *contact you here* very soon 😊\n*You're now part of #LAbelleza440* ✨"
        elif match and len(user_facing) < 20:
            user_facing = ("¡Listo! 💙 En cuanto nuestra coordinadora de cirugía plástica esté disponible, "
                           "*te contactará por aquí* 😊\n*Ya eres parte de #LAbelleza440* ✨")
            print("[CX] FALLBACK cierre inyectado (NOTIFY sin texto visible)", flush=True)

        # DEDUP CHECK *ANTES* de _save_message para evitar self-block.
        # _save_message persiste full_response (que contiene el literal
        # "<<<NOTIFY>>>...<<<END>>>") con direccion='saliente'. Si chequeáramos
        # dedup DESPUÉS, _already_notified_cx (que busca mensaje ILIKE '%NOTIFY%'
        # en saliente últimas 24h) encontraría el row recién insertado y trataría
        # todo NOTIFY como duplicado — bug introducido en 795519f que bloqueó
        # todos los avisos al staff desde el 25-may 06:15.
        # Mismo patrón ya aplicado en brain.py (ver comentario línea ~2374).
        # TODO(fase 2): cambiar la señal de dedup a leads_comerciales.notificado_at
        # (opción C) para desacoplar persistencia de aviso.
        already_notified = self._already_notified_cx(sender_id, canal) if notify else False
        # Regla C (CRM viejo: no re-notificar si ya tiene asesora) — solo legacy.
        # En el flujo nuevo TODO interesado que deja datos va a MedFiles.
        tiene_asesora = False
        if notify and _LEGACY_CRM:
            _lead_asg = self._check_lead_crm(sender_id)
            tiene_asesora = bool(_lead_asg and (_lead_asg.get('asesora_asignada') or '').strip())

        # Mientras se escribía esta respuesta pudo llegar otro mensaje (ej. "Buenos días" y a los 10 s
        # "quiero información"): no se envía nada; responde la del último mensaje, con todo junto.
        # Sin esto salían dos respuestas seguidas y la segunda no tenía sentido.
        if user_facing and (send or self._es_canal_instagram(canal)) and self._hay_entrante_mas_nuevo(sender_id, canal, text):
            print(f"[CX] {sender_id}: llegó otro mensaje mientras se respondía — se descarta esta respuesta", flush=True)
            return ''

        # ── FOTOS DE RESULTADOS: el paso 'fotos' deja <<<FOTOS:clave>>> → se mandan las fotos de MedFiles ──
        _fotos = []
        _mf = re.search(r'<<<FOTOS:([a-z_]+)>>>', user_facing or '')
        if _mf:
            _fotos = self._fotos_resultados(_mf.group(1), texto=self._texto_reciente(history, text))
            from core.pasos_cx import sin_fotos, FOTOS_CON_FICHA
            if _fotos:
                user_facing = user_facing.replace(_mf.group(0), '<<<PARTE>>>' if send else
                                                  '\n'.join(f"📸 {t}: {u}" for t, u in _fotos))
            elif FOTOS_CON_FICHA in user_facing:
                # Ficha sin fotos disponibles (o falló la consulta): se quita el anuncio y sigue el mensaje normal
                user_facing = re.sub(r'\n*' + re.escape(FOTOS_CON_FICHA) + r'\n*' + re.escape(_mf.group(0)), '', user_facing)
            else:
                user_facing = sin_fotos(user_facing, _mf.group(0))

        # (24-nov, Dr.) «Tu siguiente paso puede ser…» completo solo la primera vez; si ya salió, el cierre es corto (con 1 o 2)
        # Ya escogió el paso (o pidió datos / dio las gracias): no se le vuelve a ofrecer «1 o 2»
        if user_facing and (re.search(r'nombre completo', user_facing, re.I)
                            or (isinstance(_paso, dict) and _paso.get('paso') in ('post_elige', 'post_gracias'))):
            user_facing = user_facing.replace("\n\n" + CIERRE_PASO_CORTO, '').replace(CIERRE_PASO_CORTO, '').rstrip()
            if isinstance(_paso, dict) and _paso.get('paso') in ('post_elige', 'post_gracias') and BLOQUE_SIGUIENTE_PASO in user_facing:
                user_facing = re.sub(r'\n*¿Tienes alguna (otra )?\*?pregunta o duda\*?[^\n]*\s*$', '',
                                     user_facing.split(BLOQUE_SIGUIENTE_PASO)[0].rstrip()).rstrip()
        if user_facing and BLOQUE_SIGUIENTE_PASO in user_facing and any(
                'Tu siguiente paso puede ser' in (m.get('content') or '') for m in (history or [])
                if m.get('role') == 'assistant' and isinstance(m.get('content'), str)):
            _k = user_facing.find(BLOQUE_SIGUIENTE_PASO)
            _antes = re.sub(r'\n*¿Tienes alguna (otra )?\*?pregunta o duda\*?[^\n]*\s*$', '', user_facing[:_k].rstrip()).rstrip()
            user_facing = ((_antes + "\n\n") if _antes else '') + CIERRE_PASO_CORTO + user_facing[_k + len(BLOQUE_SIGUIENTE_PASO):]
        # (4-dic, Dr.: «el bot está más rígido») El menú «1 o 2» no va en TODAS las respuestas: si el mensaje anterior del bot
        # ya lo traía, esta respuesta cierra con una invitación corta y conversacional (sigue guiando a la asesoría)
        if user_facing and CIERRE_PASO_CORTO in user_facing:
            _ult_menu = next((m.get('content') or '' for m in reversed(history or [])
                              if m.get('role') == 'assistant' and isinstance(m.get('content'), str)), '')
            if 'Respóndeme *1* o *2*' in _ult_menu or 'Tu siguiente paso puede ser' in _ult_menu:
                user_facing = user_facing.replace(CIERRE_PASO_CORTO, CIERRE_SUAVE)
        # (4-dic, caso Yuli) Continuación de lo que venía escribiendo: la respuesta anterior ya invitó, esta no repite el cierre
        if user_facing and (getattr(self, '_continuacion', False) or getattr(self, '_modo_apoyo', False)) and '<<<' not in user_facing \
                and not re.search(r'nombre completo', user_facing, re.I):
            from core.pasos_cx import MENU_OPCIONES, CIERRE_CORTO
            _sin = user_facing
            for _c in (CIERRE_DUDAS, BLOQUE_SIGUIENTE_PASO, CIERRE_PASO_CORTO, CIERRE_SUAVE, MENU_OPCIONES, CIERRE_CORTO):
                _sin = _sin.replace(_c, '')
            _sin = re.sub(r'\n{3,}', '\n\n', _sin).strip()
            if _sin:
                user_facing = _sin
        # (8-dic) Paciente conocida que volvió con una pregunta: primero el saludo con su nombre, luego la respuesta
        if user_facing and getattr(self, '_saludo_conocida', '') and '<<<' not in user_facing:
            user_facing = self._saludo_conocida + '\n\n' + user_facing
            self._saludo_conocida = ''
        # (6-dic, caso Saris) Si el mensaje ya es una despedida («Cuando estés lista…»), no lleva menú ni invitación pegada al final
        if user_facing and re.search(r'cuando est[eé]s lista|t[oó]mate (el|tu) tiempo|tomarse el tiempo', user_facing, re.I):
            from core.pasos_cx import MENU_OPCIONES, CIERRE_CORTO
            for _c in (CIERRE_DUDAS, BLOQUE_SIGUIENTE_PASO, CIERRE_PASO_CORTO, CIERRE_SUAVE, MENU_OPCIONES, CIERRE_CORTO):
                user_facing = user_facing.replace(_c, '')
            user_facing = re.sub(r'\n{3,}', '\n\n', user_facing).strip()
        _tel_m = '' if self._es_canal_instagram(canal) else sender_id
        _local = moneda_local(_tel_m, history, text)
        if user_facing and es_internacional(_tel_m, history, text):
            user_facing = ajustar_internacional(user_facing, _local)
        elif user_facing and (pide_dolares(history, text) or _local):
            user_facing = agregar_usd(user_facing, _local)
        # (8-dic) Otro tema (vendedor, proveedor, empleo…): solo el mensaje aprobado, sin menú de asesoría ni «ya tiene tus datos»
        if user_facing and notify and 'otro_tema' in notify.lower():
            user_facing = "¡Gracias por escribirnos! 💙 Le paso tu mensaje a nuestro equipo y *te contactarán por aquí* muy pronto 😊"
        if user_facing and self._es_canal_instagram(canal):
            user_facing = ajustar_instagram(user_facing, tiktok=getattr(self, '_red', 'instagram') != 'instagram')
            if not (notify and re.search(r'otro_tema|urgencia', notify, re.I)):
                user_facing = aplicar_campana(user_facing, history, text)
        if user_facing and getattr(self, '_vino_audio', False):
            _np2 = _nombre_promo(sender_name or '')
            _perfil2 = (_np2[0].split()[0] if _np2 and _np2[0] else '').lower()
            def _sin_nombre(m):
                return m.group(0) if m.group(2).lower() == _perfil2 else f"{m.group(1)}!"
            user_facing = re.sub(r'^(¡?(?:Hola|Holi|Qué gusto|Mucho gusto|Bienvenida|Bienvenido)),? ([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)(?: [A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)?!',
                                 _sin_nombre, user_facing, count=1)
        if user_facing:
            user_facing = self._con_coordinadora(user_facing)
        _visible = user_facing
        if user_facing and _ingles:
            _visible = self._con_coordinadora(self._traducir_en(user_facing, text, history))
        # (6-dic, caso Olaris) Ya dejó sus datos y solo agradece («Ok», «Gracias», «Muchas gracias»): se le contestó una vez;
        # no se repite el mismo cierre cada vez. Y nunca se manda dos veces seguidas la misma respuesta.
        if user_facing and send:
            _bots_h = [m.get('content') for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]
            _ult_bot = re.sub(r'<<<[A-Z_]+>>>.*?<<<END[A-Z_]*>>>|<<<[^>]*>>>', '', _bots_h[-1], flags=re.S) if _bots_h else ''
            _norm = lambda t: re.sub(r'[^a-záéíóúñ0-9]+', '', (t or '').lower())
            _ya_lead = any('<<<NOTIFY>>>' in b for b in _bots_h)
            _solo_gracias = bool(re.fullmatch(r'[\s¡!.,😊🙏💙❤️👍🙌🥰]*(ok(ay|is)?|okey|listo|vale|dale|bueno|perfecto|de acuerdo|'
                                              r'(muchas |mil )?gracias( a (ti|usted|ustedes))?( doctor| doc)?|gracias+|grac|'
                                              r'bendiciones|am[eé]n|feliz (d[ií]a|tarde|noche))[\s¡!.,😊🙏💙❤️👍🙌🥰]*',
                                              re.sub(r'^🎤\s*', '', (text or '').strip().lower())))
            # (6-dic, caso Saris) «Disculpe», «Gracias» sin lead: si ya se despidió o ya le dimos el menú, no se le
            # vuelve a mandar el menú. «Gracias» después del menú → despedida corta con las redes (una sola vez)
            _t_c = re.sub(r'^🎤\s*', '', (text or '').strip())
            if not _ya_lead and _bots_h and RE_SOLO_CORTESIA.fullmatch(_t_c) and not (isinstance(_paso, dict) and _paso.get('paso') == 'datos'):
                if re.search(r'drgio440\.com|cuando est[eé]s lista|no te preocupes', _ult_bot or '', re.I) \
                        or not re.search(r'gracias', _t_c, re.I):
                    print(f"[CX] {sender_id}: cortesía suelta («{_t_c[:20]}») — silencio", flush=True)
                    return ''
                if re.search(r'Respóndeme \*1\* o \*2\*|Tu siguiente paso|te agendo tu', _ult_bot or ''):
                    _redes = 'drgio440.com' in '\n'.join(_bots_h)
                    user_facing = _visible = (f"¡Con gusto{', ' + _nom_perfil if _nom_perfil else ''}! 💙 Quedo atenta para lo que necesites 😊"
                                              + ('' if _redes else "\n\nMientras tanto, conoce *resultados reales y testimonios* del Dr. Gio:\n"
                                                 "📸 Instagram: *@drgiovannifuentes*\n🌐 Web: *www.drgio440.com*"))
            if (_ya_lead and _solo_gracias and re.search(r'te (escribir[aá]|contactar[aá]|llamar[aá])', _ult_bot or '')) \
                    or (_ult_bot and _norm(_ult_bot) == _norm(re.sub(r'<<<PARTE>>>', '', _visible))):
                print(f"[CX] {sender_id}: no se repite el cierre / la misma respuesta — silencio", flush=True)
                return ''
        if user_facing:
            if send:
                print(f"[CX] sending reply len={len(_visible)} via canal={canal} to={sender_id}", flush=True)
                client = self.instagram if canal.startswith('instagram') else self.whapi
                partes = [x.strip() for x in _visible.split('<<<PARTE>>>') if x.strip()]
                # (6-dic, Dr.) Modo espejo: si mandó audio, primero una nota de voz corta; el texto completo sale igual debajo
                if getattr(self, '_vino_audio', False) and not canal.startswith('instagram') and hasattr(client, 'send_audio'):
                    try:
                        from core import voz
                        _comp = voz.voces_comparar(sender_id)
                        if _comp:
                            # Prueba del Dr.: la misma respuesta en varias voces, cada una con su nombre
                            for _v, _u in voz.notas_comparar(_visible, self.api_key, text, _comp):
                                client.send_text(sender_id, f"🎙️ Voz: *{_v.capitalize()}*")
                                time.sleep(0.8)
                                client.send_audio(sender_id, _u)
                                time.sleep(1.5)
                        elif voz.habilitada(sender_id):
                            _url_voz, _ = voz.nota_de_voz(_visible, self.api_key, text)
                            if _url_voz:
                                _rv = client.send_audio(sender_id, _url_voz)
                                print(f"[CX] nota de voz enviada: {_rv if isinstance(_rv, dict) and 'error' in _rv else 'OK'}", flush=True)
                                time.sleep(1.5)
                    except Exception as _e:
                        print(f"[CX] voz err (sigue con texto): {_e}", flush=True)
                for _k, _parte in enumerate(partes[:-1]):
                    try: client.send_text(sender_id, _parte)
                    except Exception as e: print(f"[CX] parte send err: {e}", flush=True)
                    time.sleep(1.2)
                    if _k == 0 and _fotos:
                        for _t, _u in _fotos:
                            try:
                                if hasattr(client, 'send_image'): client.send_image(sender_id, _u, _t)
                                else: client.send_text(sender_id, f"📸 {_t}: {_u}")
                            except Exception as e: print(f"[CX] foto send err: {e}", flush=True)
                            time.sleep(1.5)
                r = client.send_text(sender_id, partes[-1] if partes else _visible)
                if isinstance(r, dict) and 'error' in r:
                    print(f"[CX] ❌ SEND ERROR canal={canal} error={r.get('error')!r} body={r.get('body','')!r}", flush=True)
                else:
                    print(f"[CX] ✅ send_text OK result={r}", flush=True)
            else:
                print(f"[CX] send=False — reply delegado al caller len={len(user_facing)}", flush=True)
            # Se guarda lo que vio el paciente (bienvenida/bloques fijos incluidos) + el bloque NOTIFY interno,
            # así el historial que lee la IA en el siguiente mensaje coincide con la conversación real.
            _guardado = re.sub(r'\n*<<<PARTE>>>\n*', '\n\n', user_facing)
            if _fotos:
                _guardado += f"\n\n<<<FOTOS_ENVIADAS:{_mf.group(1)}>>>"
            if _fotos and send:
                _guardado = _guardado.replace(_visible.split('<<<PARTE>>>')[0].strip(),
                                              _visible.split('<<<PARTE>>>')[0].strip() + '\n' + '\n'.join(f"[FOTO enviada: {t}]" for t, _ in _fotos), 1)
            if match:
                _guardado += '\n\n<<<NOTIFY>>>' + match.group(1) + '<<<END>>>'
            if _pendiente_blk:
                _guardado += '\n\n<<<PENDIENTE>>>' + _pendiente_blk + '<<<END_PENDIENTE>>>'
            self._save_message(sender_id, sender_name, _guardado, 'saliente', 'bot', canal=canal)

        if notify:
            fields = self._parse_notify(notify)
            self._validate_notify_fields(fields, history, sender_name, sender_id)
            _falt = self._datos_faltantes(fields, history, text) if _sin_tildes((fields.get('interes') or '').lower())[:5] in ('aseso', 'valor') else []
            if _falt:
                fields['incompleto'] = ', '.join(_falt)
            print(f"[CX] NOTIFY fields={fields}", flush=True)
            if already_notified:
                print(f"[CX] NOTIFY duplicado para {sender_id} — skip (ya notificado <24h)", flush=True)
            elif tiene_asesora:
                print(f"[CX] NOTIFY omitido para {sender_id} — lead ya tiene asesora asignada (regla C)", flush=True)
            else:
                self._coord_recien = ''
                self._notify_lead(fields, sender_id, canal=canal,
                                  history=history, ultimo_bot=user_facing)
                # 4-dic (Dr.): que sepa el nombre de la coordinadora que le tocó
                _cn = getattr(self, '_coord_recien', '')
                if _cn and send:
                    _linea = (f"👩‍💼 Your patient coordinator is *{_cn}* 💙" if _ingles
                              else f"👩‍💼 Tu coordinadora de cirugía plástica es *{_cn}* 💙")
                    try:
                        time.sleep(1.2)
                        _cli = self.instagram if canal.startswith('instagram') else self.whapi
                        _cli.send_text(sender_id, _linea)
                        self._save_message(sender_id, sender_name, _linea, 'saliente', 'bot', canal=canal)
                    except Exception as _e:
                        print(f"[CX] linea coordinadora err: {_e}", flush=True)

        # El lead ya se creó en un mensaje anterior: lo nuevo (ciudad, correo, número real) se agrega en MedFiles
        if not notify and any(m.get('role') == 'assistant' and isinstance(m.get('content'), str) and '<<<NOTIFY>>>' in m['content']
                              and not re.search(r'urgencia|otro_tema', m['content'], re.I) for m in (history or [])):
            try:
                self._completar_lead(sender_id, history, text, canal)
            except Exception as _e:
                print(f"[CX] completar lead err: {_e}", flush=True)

        return re.sub(r'\n*<<<PARTE>>>\n*', '\n\n', _visible)


def _now_iso():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
