"""Control de pasos del bot de cirugías: el CÓDIGO decide en qué paso va la conversación
(no la IA), le dice a la IA qué escribir en este turno y arma el mensaje final con las
partes aprobadas (preguntas de orientación, fichas, cierre con el siguiente paso).

Pasos:
  bienvenida   primer contacto (lo arma ajustar_respuesta_cx)
  orientar     el paciente describe una zona (abdomen, senos, glúteos) → preguntas fijas
  recomendar   respondió las preguntas de orientación → por qué + ficha + cierre
  procedimiento nombra un procedimiento nuevo → ficha + cierre
  duda         cualquier pregunta o comentario → respuesta corta de la IA + cierre
  elige        pide la asesoría o la valoración → pedido de datos (ajustar_respuesta_cx)
  datos        responde al pedido de datos → flujo de NOTIFY de siempre
  fotos        pide ver fotos / resultados / antes y después → fotos reales de MedFiles + cierre
"""
import re
from core.fichas_cx import FICHAS, expandir_fichas, bloque_precio, pide_precio

MARCA_ORIENTAR = 'Para orientarte mejor sobre el procedimiento ideal para ti'

ORIENTAR = {
    'abdomen': ("¡Te entiendo! 💙 Es algo muy común y tiene muy buena solución.\n\n"
                f"{MARCA_ORIENTAR}:\n"
                "👶 ¿Has tenido *hijos* o has *bajado mucho de peso*?\n"
                "🤏 ¿Sientes la *piel del abdomen floja*, con *estrías* o que cuelga, o es más *grasa que se pellizca*? 😊"),
    'senos': ("¡Te entiendo! 💙 Hay varias opciones según lo que buscas.\n\n"
              f"{MARCA_ORIENTAR}:\n"
              "👙 ¿Buscas más *volumen*, *levantarlos*, *reducir su tamaño* o una combinación?\n"
              "🤱 ¿Has *lactado* o has tenido *cambios de peso*? 😊"),
    'gluteos': ("¡Te entiendo! 💙 Tenemos muy buenas opciones para los glúteos.\n\n"
                f"{MARCA_ORIENTAR}:\n"
                "🍑 ¿Buscas más *volumen* o mejorar la *forma*?\n"
                "🤏 ¿Tienes *grasa localizada* en abdomen, cintura o espalda? 😊"),
}

TURISMO = ("¡Claro! 💙 Nuestros *planes de turismo médico todo incluido* te acompañan en tu cirugía y recuperación: "
           "*hospedaje* en recovery house u hotel, *alimentación*, *enfermería* y más ✈️\n\n"
           "Nuestra *coordinadora de cirugía plástica* te explica el plan completo en tu *asesoría virtual gratuita* 😊")

# Respuestas cortas por tema (si pregunta la marca, solo la marca; si pregunta la técnica, solo la técnica)
SENOS_TEMAS = {
    'marca': "🏷️ Trabajamos con implantes *Motiva*, *Silimed* y *Eurosilicone*, marcas reconocidas a nivel mundial.",
    'preserve': ("✨ La técnica *Motiva Preservé* es un aumento *mínimamente invasivo* que *preserva tus tejidos*: "
                 "*incisión pequeña*, menos inflamación y *recuperación más rápida*."),
    'plano': ("📐 El implante puede ir *sobre el músculo* (subglandular o subfascial) o *detrás del músculo* "
              "(submuscular o dual plane); el Dr. elige según tu tejido y el resultado que buscas."),
    'via': "✂️ El implante entra por el *surco* debajo del seno (la cicatriz queda escondida) o por el *borde de la areola*.",
    'tamano': "📏 El Dr. escoge el *perfil, tamaño y volumen* del implante según tu anatomía y lo que buscas.",
    'recuperacion': "⏱️ Con implantes retomas actividades suaves en *1 semana*, con sostén postquirúrgico.",
    'tecno_general': ("🔬 La *lipoescultura 360* se realiza con *tecnología*. La que más usa el Dr. Gio es *Argón Plasma*, "
                      "que ayuda a la *retracción de la piel*; también usa *J Plasma*, *VASER* y *MicroAire*. "
                      "La combinación ideal la define el Dr. según tu caso."),
    'argon': "🔬 *Argón Plasma* es la tecnología que más usa el Dr. Gio: energía de plasma que ayuda a la *retracción y firmeza de la piel* después de la lipo.",
    'jplasma': "🔬 *J Plasma* usa plasma frío para *tensar la piel desde adentro* y mejorar la firmeza.",
    'vaser': "🔬 *VASER* usa *ultrasonido* para *emulsionar la grasa* y retirarla con menos trauma, ayudando a *definir* la silueta.",
    'microaire': "🔬 *MicroAire* es una cánula con *vibración* que permite retirar la grasa de forma más *uniforme* y precisa.",
    'retraction': "🔬 *Retraction* es un láser que estimula la *retracción de la piel*; el Dr. lo usa en *casos puntuales*.",
    'tecno_precio': "💰 El valor de la tecnología depende de tu caso; nuestra *coordinadora de cirugía plástica* te lo explica en tu *asesoría virtual gratuita*.",
    'asia': ("🩺 Algunas pacientes consultan por síntomas que relacionan con sus implantes, como *cansancio*, *dolores articulares* "
             "o *molestias generales*; es lo que se conoce como *síndrome de ASIA* o enfermedad del implante mamario. "
             "El Dr. Gio evalúa tu caso y si está indicado *retirarlos (explantación)*."),
    'reconstruccion': ("🌸 En la explantación el seno se *reconstruye con tu propio tejido*, *sin implantes*. Se puede complementar con "
                       "*lipotransferencia de grasa* para dar volumen y, a veces, se requiere *pexia* (levantamiento) con la técnica "
                       "que corresponda a tu caso: *periareolar*, *vertical*, *en L* o *en T*."),
}

CICATRICES_SENOS = ("¡Claro! 💙 En el *levantamiento (pexia)* y la *reducción* la técnica depende de cada caso, "
                    "buscando siempre *la menor cicatriz posible*:\n\n"
                    "⭕ *Periareolar:* cicatriz solo *alrededor de la areola*. Para descensos leves.\n"
                    "📍 *Vertical:* alrededor de la areola y una *línea vertical* hacia abajo. Para descensos moderados.\n"
                    "↪️ *En L:* alrededor de la areola, vertical y una línea corta *hacia afuera*, *sin cicatriz hacia el escote*.\n"
                    "⊥ *En T invertida:* alrededor de la areola, vertical y en el *surco*. Para descensos grandes o reducciones de mucho volumen.\n\n"
                    "Si además quieres más volumen, la pexia se hace *con implantes*.")

VERIFICAR = ("¡Sí! 💙 El *Dr. Giovanni Fuentes* es *Cirujano Plástico, Estético y Reconstructivo certificado* "
             "y *Miembro de la Sociedad Colombiana de Cirugía Plástica* 🏅\n\n"
             "Puedes verificarlo aquí:\n\n"
             "🏅 *Sociedad Colombiana de Cirugía Plástica*\n"
             "https://cirugiaplastica.org.co/buscar-cirujano/\n"
             "Escribe el nombre *Giovanni Fuentes*, elige la ciudad *Barranquilla* y toca *Buscar*.\n\n"
             "🪪 *RETHUS — Ministerio de Salud* (registro oficial de profesionales de la salud)\n"
             "https://web.sispro.gov.co/THS/Cliente/ConsultasPublicas/ConsultaPublicaDeTHxIdentificacion.aspx\n"
             "En *Tipo de identificación* elige *Cédula de Ciudadanía*, escribe *72248179*, completa el código de la imagen "
             "y toca *Consultar*: aparece como especialista en *Cirugía Plástica* (RETHUS CMC2017-222322).")

RECORDAR_DATOS = ("Cuando quieras, déjame tus datos para que *nuestra coordinadora de cirugía plástica te contacte* 😊\n"
                  "👤 *Nombre completo* · 📧 Correo · 📍 Ciudad · ✨ Procedimiento de interés _(estos tres, opcionales)_")

# Fotos de resultados (4-nov): se mandan cuando las pide; con la ficha se ofrecen en una línea
RE_FOTOS = re.compile(r'\b(fotos?|fotitos|im[aá]genes|antes y despu[eé]s|casos reales|resultados reales|'
                      r'(ver|ense[ñn]ar|mostrar|muestr\w*|tienes?|tiene) (unos |algunos |los |sus |de )?(resultados|trabajos|casos))\b', re.I)
# (14-dic, caso paciente de México: «¿tiene que le tome una foto?», «¿cómo le tomo la foto?») = SUS fotos, no pide ver resultados
RE_FOTOS_PROPIAS = re.compile(r'(te|les?) (env[ií]o|mando|paso|comparto|adjunto)|enviar(te|les)? (mis|unas|las)|mis fotos|\[(IMAGEN|MEDIA)\]|'
                              r'\b(tom|sac)\w*\s+(\w+\s+){0,2}fotos?|\bfotos? (m[ií]as?|de mi|de mis)\b|'
                              r'\bc[oó]mo (le |me |te |se )?(tomo|tomar|saco|sacar|mando|mandar|env[ií]o|enviar)\b', re.I)
FOTOS_CON_FICHA = "📸 Aquí te dejo algunos *resultados reales* del Dr. Gio para que vayas viendo 👇"
FINANCIACION_FINANMED = ("💳 Y si lo necesitas, puedes *financiar tu cirugía con Finanmed*: créditos de 24 a 72 meses "
                         "con cuota fija (sujetos a su estudio).")
# (4-dic, Dr.) Plan propio de abonos «Planifica tu cirugía» — NO aplica para la promo de los 10 cupos
FINANCIACION = ("💳 Puedes pagarla con nuestro plan *Planifica tu cirugía*: separas tu fecha y vas *abonando a tu ritmo* "
                "hasta antes de tu cirugía, sin créditos (aplican términos y condiciones). Y si prefieres, también puedes "
                "*financiarla con Finanmed*: créditos de 24 a 72 meses con cuota fija (sujetos a su estudio).")


def pide_fotos(t):
    return bool(RE_FOTOS.search(t or '')) and not RE_FOTOS_PROPIAS.search(t or '')


def _clave_conversada(history):
    for m in reversed(history or []):
        if m.get('role') == 'user' and isinstance(m.get('content'), str):
            c = clave_de(m['content'])
            if c:
                return c
    for m in reversed(history or []):
        if m.get('role') == 'assistant' and isinstance(m.get('content'), str):
            c = clave_de(m['content'])
            if c:
                return c
    return None


def sin_fotos(texto, marcador):
    """No hay fotos de ese procedimiento en MedFiles: se cambia el anuncio por remitir a la asesoría e Instagram."""
    antes, _, despues = texto.partition(marcador)
    m = re.search(r'en \*([^*]+)\*', antes)
    proc = m.group(1) if m else 'ese procedimiento'
    return (f"¡Claro! 💙 Por aquí no tengo fotos de *{proc}*, pero en tu *asesoría virtual gratuita* 💻 nuestra coordinadora de cirugía plástica "
            f"te muestra *casos reales*, y también puedes ver resultados en Instagram *@drgiovannifuentes* 📸"
            + despues.replace('<<<PARTE>>>', ''))

DISCULPA_CONTACTO = ("¡Mil disculpas por la espera! 🙏💙 Nuestras coordinadoras de cirugía plástica han tenido mucha demanda estos días.\n\n"
                     "Ya le avisé nuevamente a tu coordinadora para que te contacte *lo antes posible* por aquí 📲\n\n"
                     "Mientras tanto, si tienes alguna pregunta, con gusto te ayudo 😊")
FALTAN_DATOS_CONTACTO = ("¡Disculpa la espera! 🙏💙 Para que nuestra coordinadora de cirugía plástica pueda contactarte, aún me faltan tus datos:")

FRASE_ASESORA = ("En tu *asesoría virtual gratuita* nuestra *coordinadora de cirugía plástica* te orienta "
                 "según tu caso, y el Dr. Gio lo confirma en tu valoración 👨‍⚕️")

# Procedimiento → clave de ficha (lo más específico primero)
_CLAVES = [
    (r'abdominoplastia inversa', 'abdominoplastia_inversa'),
    (r'mini ?abdomino', 'miniabdominoplastia'),
    (r'lipo ?abdomino', 'lipoabdominoplastia'),
    (r'mommy|mam[aá] makeover', 'mommy_makeover'),
    (r'abdominoplast|abdomino\b|cirug[ií]a de abdomen', 'abdominoplastia'),
    (r'lipotransfer|transferencia gl[uú]te|\bbbl\b|gl[uú]teos? con (mi )?(propia )?grasa', 'lipotransferencia'),
    (r'gluteoplastia|implantes? de gl[uú]te', 'gluteoplastia_implante'),
    (r'(cambi|recambi|renov|reemplaz)\w* (de |los |mis |las )*(implantes?|pr[oó]tesis)', 'cambio_implantes'),
    (r'explant|(retir|sac|quit)\w* (los |mis )?(implantes|pr[oó]tesis)', 'explantacion'),
    (r'reducci[oó]n (de (los |mis )?senos|mamaria)|mamoplastia de reducci|reducir (los |mis )?senos|\bla reducci[oó]n\b', 'reduccion'),
    (r'pexia|levantamiento de senos|levantar (los |mis )?senos|senos ca[ií]dos', 'pexia'),
    (r'aumento de senos|mamoplastia( de aumento)?|implantes? mamari|implantes? de senos|aumentar (los )?senos', 'mamoplastia_aumento'),
    (r'ginecomast|tetillas?|pecho de (hombre|mujer)|senos de hombre|bubis de hombre', 'ginecomastia'),
    (r'blefaro|p[aá]rpados', 'blefaroplastia'),
    (r'papada', 'papada'),
    (r'otoplast|orejas', 'otoplastia'),
    (r'lifting facial|ritidoplast|ritidectom', 'lifting_facial'),
    (r'braquioplast|lifting (de )?(brazos|piernas|muslos)', 'lifting_extremidades'),
    (r'lipo(escultura|succi[oó]n|sucion)?\b|liposcultura|lipocultura', 'lipoescultura'),
]


def clave_de(texto):
    t = (texto or '').lower()
    for patron, clave in _CLAVES:
        if re.search(patron, t):
            return clave
    return None


# (8-dic, Dr.) Pide VARIAS cirugías en un mensaje («lipo con transferencia glútea, lipo en brazos y mastopexia»): antes el bot
# solo hablaba de una (o de glúteos) y la conversación se enredaba. Ahora va una línea por cada una y una sola pregunta.
RE_LIPO_BRAZOS = r'lipo\w*\s+(de|en)\s+(los\s+)?brazos'
LIPO_BRAZOS = "La *lipo de brazos* retira la grasa localizada para *afinarlos*; si hay piel sobrante se combina con *braquioplastia*"


def claves_en(texto):
    """Procedimientos que nombra el mensaje, en el orden en que los dice (sin repetir los que ya incluye otro)."""
    t = (texto or '').lower()
    hallados = []
    for patron, clave in _CLAVES:
        m = re.search(patron, t)
        if m and clave not in [c for _, c in hallados]:
            hallados.append((m.start(), clave))
    if re.search(RE_LIPO_BRAZOS, t):
        hallados.append((re.search(RE_LIPO_BRAZOS, t).start(), 'lipo_brazos'))
    claves = [c for _, c in sorted(hallados)]
    if 'lipoabdominoplastia' in claves:
        claves = [c for c in claves if c not in ('lipoescultura', 'abdominoplastia')]
    if 'pexia' in claves:
        claves = [c for c in claves if c != 'mamoplastia_aumento']
    if 'lipo_brazos' in claves and 'lipoescultura' in claves and len(re.findall(r'\blipo', t)) < 2:
        claves.remove('lipoescultura')   # «lipo en brazos» sola no es lipoescultura 360
    return claves


def que_es(clave):
    """Primera frase de la ficha (qué es), para la lista corta."""
    if clave == 'lipo_brazos':
        return LIPO_BRAZOS
    f = FICHAS.get(clave) or ''
    return f.split(' ✨', 1)[0].strip() if f else ''


def _titulo(clave):
    f = FICHAS.get(clave)
    m = re.search(r'\*([^*\n]+)\*', f) if f else None
    return m.group(1) if m else clave


_ZONAS = {
    'abdomen': (r'\b(barriga|barriguita|panza|abdomen|abdominal|est[oó]mago|vientre|pipa|llanta|gordito)\b',
                r'abdominoplast|abdomino\b|mini ?abdomino|lipo ?abdomino|mommy'),
    'senos': (r'\b(senos?|busto|pechos?|bubis|mamas?)\b',
              r'aument|implante|pexia|levant|reducc|reducir|explant|mamoplastia|ca[ií]dos|grandes|peque[ñn]os|retirar|'
              r'gineco|\bhombre\b|masculin|\bsoy un\b'),
    'gluteos': (r'\b(cola|colita|gl[uú]teos?|nalgas|pompis)\b',
                r'lipotransfer|implante|gluteoplastia|\bbbl\b'),
}


def zona_a_orientar(texto):
    t = (texto or '').lower()
    for zona, (si, no) in _ZONAS.items():
        if re.search(si, t) and not re.search(no, t):
            return zona
    return None


def _es_pregunta(t):
    return '?' in t or bool(re.search(r'\b(cu[aá]nto|precio|valor|qu[eé] es|c[oó]mo es|incluye|cu[aá]l es)\b', t, re.I))


def _es_eleccion(t):
    if _es_pregunta(t):
        return False
    return bool(re.search(r'\b(valoraci[oó]n|consulta(r)? (con|del|para)|cita con (el )?(dr|doctor)|asesor[ií]a)\b', t, re.I)
                or re.search(r'^\s*(la )?(primera|segunda|opci[oó]n \d)\s*$', t, re.I))


def _textos_bot(history):
    return [m.get('content') for m in (history or []) if m.get('role') == 'assistant' and isinstance(m.get('content'), str)]


def _procedimiento_conversado(history):
    # El último procedimiento del que habló el paciente (para retomar la conversación)
    for m in reversed(history or []):
        if m.get('role') == 'user' and isinstance(m.get('content'), str):
            c = clave_de(m['content'])
            if c:
                return _titulo(c)
    return None


# Llega decidido a agendar ("quiero agendar para lipo", "quiero una cita", "quiero operarme"): lead caliente.
# No se le manda ficha ni preguntas de orientación: de una se le piden los datos.
_MESES = r'enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre'
RE_AGENDAR = re.compile(r'\b(agendar(me)?|ag[eé]nd(a|e)me|separar|apartar|reservar|programar)\b'
                        r'|\b(sacar|pedir|tener|quiero|quisiera|necesito)\s+(una\s+)?cita\b'
                        r'|\b(quiero|quisiera)\s+operarme\b|\bme\s+quiero\s+operar\b'
                        # (4-dic, Dr.) otras señales de que se quiere operar: «quiero hacerme la lipo», «ya me decidí»,
                        # «estoy decidida/lista», «me quiero operar el próximo mes / en enero»
                        r'|\b(quiero|quisiera)\s+hacerme\s+(la|el|una|un|mi|mis|los|las)\b|\bme\s+(quiero|quisiera)\s+hacer\s+(la|el|una|un|mis|los|las)\b'
                        r'|\bya\s+(me\s+)?decid[ií]\b|\bestoy\s+(decidid[ao]|list[ao]|segur[ao])\b'
                        r'|\b(operarme|operar|operaci[oó]n|cirug[ií]a)\s+(para|en|el|este|esta|a\s+(principios|finales|mediados)\s+de)\s+(el\s+)?'
                        r'(pr[oó]ximo\s+|siguiente\s+|este\s+)?(mes|semana|a[nñ]o|' + _MESES + r')\b', re.I)
# (4-dic) Preguntas que también son lead caliente: fecha / cupo / disponibilidad para un mes, cómo separar la fecha
RE_CALIENTE_PREGUNTA = re.compile(
    r'\b(disponibilidad|cupos?|fechas?|agenda)\b[^\n]{0,40}\b(para|en|de|este|esta|el)\b[^\n]{0,25}\b(mes|semana|a[nñ]o|' + _MESES + r')\b'
    r'|\bc[oó]mo\s+(separo|aparto|reservo)\b|\b(separar|apartar|reservar)\s+(mi\s+|la\s+)?(fecha|cupo)\b', re.I)


# Ya dejó sus datos (lead creado): agradecimientos y vuelta a escoger no reciben otra vez las opciones ni el pedido de datos
RE_GRACIAS = re.compile(r'^\s*(muchas\s+|mil\s+)?(gracias|grax|ok|okey|okay|oki|listo|perfecto|dale|vale|bueno|bien|genial|excelente|s[uú]per|'
                        r'de acuerdo|entendido|entiendo|quedo atent[oa]|quedo pendiente|esperar[eé]|espero|claro)\b[^?]{0,40}$|^\s*[👍🙏❤️💙😊🙌👌✨]+\s*$', re.I)
CIERRE_POST = "Recuerda que *nuestra coordinadora de cirugía plástica ya tiene tus datos* y te escribirá muy pronto por aquí 😊"


def _datos_lead(history):
    """Lo que quedó en el lead (del bloque NOTIFY guardado): nombre e interés."""
    todo = '\n'.join(_textos_bot(history))
    bloques = re.findall(r'<<<NOTIFY>>>(.*?)<<<END>>>', todo, re.S)
    b = bloques[-1] if bloques else ''
    nom = (re.search(r'nombre:\s*([^\n]+)', b) or [None, ''])[1].strip().split()
    interes = (re.search(r'interes:\s*([^\n]*)', b) or [None, ''])[1].strip().lower()
    modalidad = (re.search(r'modalidad:\s*([^\n]*)', b) or [None, ''])[1].strip().lower()
    nombre = nom[0].capitalize() if nom and nom[0].lower() not in ('paciente', 'sin') else ''
    return nombre, interes, modalidad


def eleccion_post(m, actual=''):
    """Qué escoge al volver a responder después de dejar sus datos → (interes, modalidad)."""
    m = m or ''
    doctor = re.search(r'valoraci|consulta|doctor|\bdr\b|m[eé]dico|presencial', m, re.I)
    if re.search(r'asesor|coordinador', m, re.I) and not re.search(r'doctor|\bdr\b|m[eé]dico', m, re.I):
        return 'asesoria', ''
    if doctor or re.search(r'\bvirtual\b', m, re.I):
        if not doctor and (actual or '').startswith('asesor'):
            return 'asesoria', ''   # "virtual" a secas con asesoría registrada: la asesoría ya es virtual
        return 'valoracion', ('presencial' if re.search(r'presencial', m, re.I) else 'virtual' if re.search(r'\bvirtual\b', m, re.I) else '')
    if re.search(r'^\s*1\b|1️⃣|la primera', m, re.I):
        return 'asesoria', ''
    if re.search(r'^\s*2\b|2️⃣|la segunda', m, re.I):
        return 'valoracion', ''
    return (actual or 'asesoria'), ''


def quiere_agendar(t):
    return (bool(RE_AGENDAR.search(t or '')) and not _es_pregunta(t or '')) or bool(RE_CALIENTE_PREGUNTA.search(t or ''))


# Reclamos: no la contactaron, una cita/valoración que no se hizo, la dejaron esperando
RE_RECLAMO_CITA = re.compile(
    r'(me|nos) (programaron|agendaron|asignaron|dieron|separaron|apartaron) (una |la |mi )?(cita|valoraci|consulta|asesor[ií]a|videollamada|llamada)|'
    r'(ten[ií]a|tengo) (una |mi )?(cita|valoraci[oó]n|consulta|asesor[ií]a)[^.?!]{0,40}(no|nunca|nadie)|'
    r'no me (la|lo|las|los) (han|ha) (hecho|realizado|dado)\b|no me (la|lo|las|los) (hicieron|hizo|realizaron)\b|'
    r'(no|nunca) (me )?(hicieron|realizaron|atendieron|conectaron) (la |mi )?(cita|valoraci|consulta|asesor[ií]a|videollamada)', re.I)
RE_RECLAMO = re.compile(
    r'no me (han|ha) (escrito|contactado|llamado|respondido|atendido|contestado)|nadie me (ha )?(escrito|contactado|llamado|respondi|contest)|'
    r'sigo esperando|todav[ií]a no me|a[uú]n no me|cu[aá]ndo me (escriben|contactan|llaman)|me dejaron (esperando|plantad)|'
    r'(nunca|no) me (llamaron|contestaron|escribieron|atendieron)|p[eé]simo servicio|mal servicio|qu[eé] falta de seriedad|'
    + RE_RECLAMO_CITA.pattern, re.I)
RECLAMO_CITA = ("¡Qué pena contigo! 🙏💙 Quiero revisar qué pasó con tu {cita}.\n\n"
                "¿Me regalas tu *nombre completo*{wa} para buscarte y que te contacten *hoy mismo*?")


def decidir_paso(history, texto):
    bots = _textos_bot(history)
    t = texto or ''
    todo = '\n'.join(bots)
    # (8-dic) El aviso de «otro tema» (vendedor, proveedor) o de urgencia no son datos de una paciente
    datos_dados = bool(re.search(r'ya eres parte de #labelleza440|(asesora|coordinadora)[^\n]{0,50}ya tiene tus datos', todo, re.I)) \
        or any('<<<NOTIFY' in b and not re.search(r'otro_tema|urgencia', b, re.I) for b in bots)
    # Reclamo (28-nov, Dr.): también en el PRIMER mensaje (antes salía la bienvenida con precios, caso @titinas1111
    # «me programaron una valoración y no me la han hecho»). Cita/valoración que no se hizo → se piden datos para buscarla.
    if RE_RECLAMO.search(t):
        return {'paso': 'reclamo', 'datos_dados': datos_dados, 'cita': bool(RE_RECLAMO_CITA.search(t))}
    if not bots:
        return {'paso': 'bienvenida'}
    ultimo = bots[-1]
    datos_pedidos = bool(re.search(r'nombre completo', todo, re.I))
    # Vuelve a escribir solo para saludar: se retoma la conversación (no se pregunta de nuevo el procedimiento)
    if re.fullmatch(r'\s*(hola|holi|buenas|buen d[ií]a|buenos d[ií]as|buenas tardes|buenas noches|hey|ola)[\s!.,😊💙👋]*', t, re.I):
        return {'paso': 'regreso', 'datos_dados': datos_dados, 'datos_pedidos': datos_pedidos and not datos_dados,
                'proc': _procedimiento_conversado(history)}
    # (4-dic) Responde «sí / dale» a la invitación corta («Cuando quieras, te agendo tu asesoría…»): se agenda
    if (not datos_dados and 'te agendo tu *asesoría virtual gratuita*' in ultimo
            and re.fullmatch(r'\s*(s[ií]+|dale|claro|ok(ey)?|listo|de una|me parece|perfecto|bueno|va|sip|por favor)[\s!.,😊💙👍]*', t, re.I)):
        return {'paso': 'agendar'}
    if pide_fotos(t):
        return {'paso': 'fotos', 'clave': clave_de(t) or _clave_conversada(history)}
    if datos_dados and RE_GRACIAS.search(t or ''):
        return {'paso': 'post_gracias'}
    # (24-nov) Ya dejó sus datos y responde «1» o «2» al cierre corto (Respóndeme 1 o 2): escoge el paso, no se le piden datos otra vez
    if datos_dados and re.fullmatch(r'\s*(1|2|1️⃣|2️⃣)\s*\W*', t) and 'Respóndeme *1* o *2*' in ultimo:
        return {'paso': 'post_elige'}
    if datos_dados and not _es_pregunta(t) and (_es_eleccion(t) or quiere_agendar(t)
                                                or re.search(r'\b(asesor[ií]a|valoraci[oó]n|consulta|presencial|virtual)\b', t, re.I)):
        return {'paso': 'post_elige'}
    if re.search(r'sociedad|certificad|rethus|verific|registrad|avalad|es (cirujano|especialista|pl[aá]stico)|t[ií]tulo|idoneidad|es real', t, re.I):
        return {'paso': 'verificar', 'datos_pendientes': bool(re.search(r'nombre completo', ultimo, re.I))
                and not re.search(r'ya eres parte de #labelleza440|<<<NOTIFY', ultimo, re.I)}
    if re.search(r'nombre completo', ultimo, re.I) and not re.search(r'ya eres parte de #labelleza440|<<<NOTIFY', ultimo, re.I):
        return {'paso': 'datos'}
    if quiere_agendar(t) and not datos_dados:
        return {'paso': 'agendar'}   # el pedido de datos lo arma ajustar_respuesta_cx
    if _es_eleccion(t):
        return {'paso': 'elige'}
    if re.search(r'turismo|hospedaje|alojamiento|recovery|hotel|d[oó]nde me (quedo|hospedo)|vengo de (otra|otro|fuera)', t, re.I):
        return {'paso': 'turismo'}
    # Preguntas técnicas de senos: se responde SOLO el tema preguntado (marca, Preservé, plano, vía, tamaño, cicatrices)
    contexto_senos = re.search(r'seno|busto|mama|pexia|levant|reducc|implante|pr[oó]tesis', t + '\n' + '\n'.join(bots[-2:]), re.I)
    pregunta_info = _es_pregunta(t) or re.search(r'\b(t[eé]cnicas?|marcas?|expl[ií]ca)', t, re.I)
    info = []
    # Tecnologías de la lipo: solo lo que pregunta
    tecno = []
    if re.search(r'argo[nń]|arg[oó]n', t, re.I): tecno.append('argon')
    if re.search(r'j\s?plasma|renuvion', t, re.I): tecno.append('jplasma')
    if re.search(r'vaser', t, re.I): tecno.append('vaser')
    if re.search(r'micro\s?aire', t, re.I): tecno.append('microaire')
    if re.search(r'retraction', t, re.I): tecno.append('retraction')
    if not tecno and re.search(r'tecnolog', t, re.I): tecno.append('tecno_general')
    if tecno and re.search(r'cu[aá]nto|precio|valor|cuesta|vale', t, re.I): tecno.append('tecno_precio')
    if tecno:
        return {'paso': 'info_senos', 'temas': tecno}
    contexto_explant = re.search(r'explant|retir\w* (los |mis )?implantes|sacar (los |mis )?implantes|asia|enfermedad del implante', t + '\n' + '\n'.join(bots[-2:]), re.I)
    if contexto_explant and (pregunta_info or re.search(r'asia|s[ií]ntomas', t, re.I)):
        if re.search(r'\basia\b|enfermedad del implante|\bbii\b|s[ií]ntoma|autoinmun|cansancio|enferm', t, re.I): info.append('asia')
        if re.search(r'c[oó]mo (queda|quedan)|reconstru|sin implante|vac[ií]o|ca[ií]d|volumen|grasa|lipotransfer|pexia|t[eé]cnica|cicatri|forma', t, re.I):
            info.append('reconstruccion')
    elif pregunta_info and contexto_senos:
        if re.search(r'marca|motiva|silimed|eurosilicone', t, re.I): info.append('marca')
        if re.search(r'preserv', t, re.I): info.append('preserve')
        if re.search(r'plano|m[uú]sculo|submuscular|subglandular|subfascial|dual', t, re.I): info.append('plano')
        if re.search(r'v[ií]a|por d[oó]nde (entra|meten|ponen)|entrada', t, re.I): info.append('via')
        if re.search(r'tama[ñn]o|\bcc\b|perfil|qu[eé] tan grande', t, re.I): info.append('tamano')
        if re.search(r't[eé]cnica|cicatri|incisi[oó]n|corte|escote|\ben (l|t)\b|periareolar|vertical', t, re.I):
            pexia = re.search(r'pexia|levant|reducc|ca[ií]d', t + '\n' + '\n'.join(bots[-2:]), re.I)
            info.append('cicatrices' if pexia else 'preserve')
        info = list(dict.fromkeys(info))
    if info:
        return {'paso': 'info_senos', 'temas': info}
    _varias = [c for c in claves_en(t) if que_es(c)]
    if len(_varias) >= 2 and not _es_pregunta(t) and 'Te cuento en corto de cada una' not in '\n'.join(bots[-2:]):
        return {'paso': 'varios', 'claves': _varias}
    if MARCA_ORIENTAR in ultimo and not _es_pregunta(t):
        zona = next((z for z, txt in ORIENTAR.items() if txt.split('\n')[-1] in ultimo), None)
        return {'paso': 'recomendar', 'zona': zona}
    todo_bot = '\n'.join(bots)
    zona = zona_a_orientar(t)
    if zona and ORIENTAR[zona] not in todo_bot and not _es_pregunta(t):
        return {'paso': 'orientar', 'zona': zona}
    clave = clave_de(t)
    m = re.search(r'Me cuentas que te interesa la \*([^*\n]+)\*', ultimo)
    if not clave and m and re.search(r'\b(s[ií]|claro|dale|ok|bueno|por favor|cu[eé]ntame)\b', t, re.I):
        clave = clave_de(m.group(1))
    if clave and not _es_pregunta(t) and _titulo(clave).lower() not in todo_bot.lower():
        return {'paso': 'procedimiento', 'clave': clave}
    return {'paso': 'duda'}


def instruccion_paso(paso):
    p = paso.get('paso')
    if p == 'recomendar':
        return ("\n\n[PASO ACTUAL — RECOMENDAR] El paciente respondió tus preguntas de orientación. "
                "Escribe en 1–2 líneas cuál procedimiento le conviene y POR QUÉ, según lo que contó "
                "(hijos/piel floja/estrías → abdominoplastia, o lipoabdominoplastia si además hay grasa; "
                "solo grasa con buena piel → lipoescultura; volumen → mamoplastia de aumento; caídos → pexia; "
                "grandes → reducción; volumen de glúteos con su grasa → lipotransferencia). "
                "En la línea siguiente SOLO el marcador <<<FICHA:clave>>>. Sin preguntas ni opciones.")
    if p == 'procedimiento':
        return (f"\n\n[PASO ACTUAL — INFORMAR] Responde '¡Excelente! 💙' y en la línea siguiente SOLO "
                f"<<<FICHA:{paso.get('clave')}>>>. Nada más.")
    if p == 'duda':
        return ("\n\n[PASO ACTUAL — RESPONDER] Responde SOLO lo que el paciente preguntó o comentó, cálido, "
                "en máximo 4 líneas. NO hagas preguntas, NO ofrezcas la asesoría ni la valoración ni opciones, "
                "NO preguntes '¿alguna otra duda?': el sistema agrega el cierre aprobado.")
    if p == 'orientar':
        return "\n\n[PASO ACTUAL — ORIENTAR] Responde solo '¡Te entiendo! 💙' (el sistema agrega las preguntas)."
    if p == 'fotos':
        return "\n\n[PASO ACTUAL — FOTOS] Responde solo '¡Claro! 💙' (el sistema manda las fotos de resultados)."
    return ''


def _quitar_cierres(texto):
    """Quita el cierre aprobado (si ya está) y cualquier pregunta u oferta de opciones al final."""
    texto = texto.split('¿Tienes alguna otra *pregunta o duda*')[0]
    texto = texto.split('¿Tienes alguna *pregunta o duda*')[0]
    texto = texto.split('Tu siguiente paso puede ser')[0]
    lineas = texto.rstrip().split('\n')
    original = list(lineas)
    while lineas and (not lineas[-1].strip()
                      or '?' in lineas[-1]
                      or re.search(r'(1️⃣|2️⃣|✅\s*\*?(asesor|valoraci)|resp[oó]ndeme|siguiente paso)', lineas[-1], re.I)):
        lineas.pop()
    # 4-dic (caso Viviana): si la respuesta ERA la pregunta («¿Cuál procedimiento te interesa?»), no se borra todo
    resto = re.sub(r'[^\wáéíóúñ]', '', '\n'.join(lineas), flags=re.I)
    if len(resto) < 60 and any('?' in l for l in original[len(lineas):]):
        return '\n'.join(original).rstrip()
    return '\n'.join(lineas).rstrip()


def _ficha(clave):
    cuerpo, ok = expandir_fichas(f'<<<FICHA:{clave}>>>')
    return cuerpo if ok else ''


def _clave_recomendada(texto_ia, mensaje, zona):
    clave = clave_de(texto_ia)
    if clave:
        return clave
    m = (mensaje or '').lower()
    if zona == 'abdomen':
        piel = re.search(r'(hijo|embaraz|piel|floj|estr[ií]a|cuelg|baj[eé]|bajado)', m) and not re.search(r'\bno (tengo|he tenido) hijos\b', m)
        grasa = re.search(r'grasa', m)
        return ('lipoabdominoplastia' if grasa else 'abdominoplastia') if piel else 'lipoescultura'
    if zona == 'senos':
        if re.search(r'(cambi|recambi|renov|reemplaz)\w* (de |los |mis |las )*(implantes?|pr[oó]tesis)', m):
            return 'cambio_implantes'
        if re.search(r'reduc|grandes|pesad|espalda', m):
            return 'reduccion'
        if re.search(r'levant|ca[ií]d', m):
            return 'pexia'
        return 'mamoplastia_aumento'
    if zona == 'gluteos':
        return 'lipotransferencia'
    return None


# Menú para escoger (cuando pide el siguiente paso o una videollamada sin decir cuál)
MENU_OPCIONES = ("*¿Cómo te gustaría dar el siguiente paso?* 😊\n\n"
                 "1️⃣ *Asesoría virtual gratuita* 💻\n"
                 "Con nuestra coordinadora de cirugía plástica, por videollamada, desde donde estés y *sin ningún compromiso*.\n\n"
                 "2️⃣ *Valoración con el Dr. Gio* 👨‍⚕️\n"
                 "Consulta médica *presencial ($250.000)* o *virtual ($160.000)* para evaluar tu caso.\n\n"
                 "Respóndeme *1* o *2* 😊")
# Tras un audio/foto, si el último mensaje del bot ya traía las opciones, no se repite el bloque completo
CIERRE_CORTO = ("¿Te puedo ayudar con algo más? 😊 Cuando quieras damos el siguiente paso: "
                "*asesoría virtual gratuita* 💻 o *valoración con el Dr. Gio* 👨‍⚕️")


def _pide_siguiente_paso(m):
    """Pide avanzar sin decir cuál opción: "una videollamada", "cómo agendo", "siguiente paso"."""
    m = m or ''
    if re.search(r'\b(asesor[ií]a|asesora|coordinadora?|valoraci[oó]n|consulta|presencial|dr\.?|doc|doctor|m[eé]dico|cirujano)\b', m, re.I):
        return False   # ya dijo cuál: eso lo maneja el pedido de datos
    return bool(re.search(r'\bvide?o ?llamada\b|\bsiguiente paso\b|\bc[oó]mo (agendo|puedo agendar|hago para agendar|me agendo|separo)\b|\bquiero agendar\b', m, re.I))


def _cierre(cuerpo, history, mensaje):
    """Cierre del mensaje: menú si pide avanzar, corto si el bloque acaba de salir, completo si no."""
    from core.brain_cx import CIERRE_DUDAS
    # Ya dejó sus datos: no se le vuelven a ofrecer las opciones
    _bots_c = _textos_bot(history)
    if re.search(r'ya eres parte de #labelleza440|(asesora|coordinadora)[^\n]{0,50}ya tiene tus datos', '\n'.join(_bots_c), re.I) \
            or any('<<<NOTIFY' in b and not re.search(r'otro_tema|urgencia', b, re.I) for b in _bots_c):
        # Si el mensaje termina preguntándole algo, no se le pega el recordatorio (queda raro después de una pregunta)
        return '' if cuerpo.rstrip().endswith('?') else CIERRE_POST
    if cuerpo.rstrip().endswith(':') or _pide_siguiente_paso(mensaje):
        return MENU_OPCIONES
    # Mandó un audio, foto o video y el bloque acaba de salir: cierre corto (a Rafael le salió 3 veces seguidas)
    previos = _textos_bot(history)
    if re.fullmatch(r'\s*\[(AUDIO|MEDIA|IMAGEN|VIDEO|DOCUMENTO|STICKER)\]\s*', mensaje or '') and previos \
            and ('Tu siguiente paso puede ser' in previos[-1] or 'Respóndeme *1* o *2*' in previos[-1]):
        return CIERRE_CORTO
    return CIERRE_DUDAS


def _sin_anuncio(cuerpo):
    """Quita la última línea si anuncia opciones ("Te ofrezco dos opciones:") y el menú va a ir después."""
    lineas = cuerpo.rstrip().split('\n')
    if lineas and lineas[-1].rstrip().endswith(':'):
        lineas.pop()
    return '\n'.join(lineas).rstrip()


def _con_cierre(cuerpo, history, mensaje):
    cierre = _cierre(cuerpo, history, mensaje)
    if cierre is MENU_OPCIONES:
        cuerpo = _sin_anuncio(cuerpo)
    return ((cuerpo + '\n\n') if cuerpo.strip() else '') + cierre


def aplicar_paso(texto, paso, history, mensaje):
    """Marco final del mensaje según el paso que decidió el código."""
    from core.brain_cx import CIERRE_DUDAS
    p = paso.get('paso')
    if p == 'agendar':
        return texto
    if p in ('post_gracias', 'post_elige'):
        nombre, interes, modalidad = _datos_lead(history)
        coma = f", {nombre}" if nombre else ''
        if p == 'post_gracias':
            return f"¡Con gusto{coma}! 💙 Nuestra coordinadora de cirugía plástica te escribirá muy pronto por aquí 😊"
        nuevo_int, nueva_mod = eleccion_post(mensaje, interes)
        que = ('tu *asesoría virtual gratuita*' if nuevo_int.startswith('asesor')
               else f"tu *valoración {nueva_mod + ' ' if nueva_mod else ''}con el Dr. Gio*")
        if nuevo_int[:5] != interes[:5] or (nueva_mod and nueva_mod != modalidad):
            return f"¡Perfecto{coma}! 💙 Le aviso a nuestra coordinadora de cirugía plástica que prefieres {que} ✅ Te escribirá muy pronto por aquí para agendarla 😊"
        return f"¡Ya tengo tus datos{coma}! ✅ Nuestra coordinadora de cirugía plástica te contactará muy pronto por aquí para agendar {que} 😊"
    if p == 'orientar':
        return ORIENTAR[paso['zona']]
    if p == 'varios':
        lineas = '\n'.join(f"• {que_es(c)}" for c in paso['claves'])
        cuerpo = ("¡Claro! 💙 Te cuento en corto de cada una:\n\n" + lineas +
                  "\n\nMuchas veces se pueden *combinar*; si conviene hacerlas juntas o por etapas lo define el Dr. Gio en tu valoración 👨‍⚕️")
        return _con_cierre(cuerpo, history, mensaje).strip()
    if p == 'fotos':
        clave = paso.get('clave')
        if not clave:
            return "¡Con gusto! 💙 ¿De qué *procedimiento* te gustaría ver resultados? 😊"
        intro = f"¡Claro! 💙 Te comparto resultados reales del Dr. Gio en *{_titulo(clave)}* 👇"
        return intro + '\n\n' + f'<<<FOTOS:{clave}>>>' + '\n\n' + _cierre(intro, history, mensaje)
    if p == 'reclamo':
        if paso.get('datos_dados'):
            return DISCULPA_CONTACTO
        if paso.get('cita'):
            que = 'valoración' if re.search(r'valoraci', mensaje or '', re.I) else 'asesoría' if re.search(r'asesor|coordinador', mensaje or '', re.I) else 'cita'
            return RECLAMO_CITA.format(cita=que, wa=' y tu *número de WhatsApp*' if paso.get('instagram') else '')
        return FALTAN_DATOS_CONTACTO + '\n' + RECORDAR_DATOS.split('\n', 1)[1]
    if p == 'regreso':
        proc = paso.get('proc')
        if paso.get('datos_dados'):
            return ("¡Hola de nuevo! 💙 Ya tenemos tus datos y *nuestra coordinadora de cirugía plástica te contactará por aquí* muy pronto"
                    + (f" para hablar de tu *{proc}*" if proc else '') + ".\n\n¿Hay algo más en lo que te pueda ayudar mientras tanto? 😊")
        saludo = "¡Hola de nuevo! 💙 " + (f"Seguimos con tu consulta sobre la *{proc}* 😊" if proc else "¿En qué más te puedo ayudar? 😊")
        return _con_cierre(saludo, history, mensaje)
    if p == 'verificar':
        return _con_cierre(VERIFICAR, history, mensaje)
    if p == 'turismo':
        return _con_cierre(TURISMO, history, mensaje)
    if p == 'info_senos':
        temas = paso['temas']
        partes = [CICATRICES_SENOS.replace('¡Claro! 💙 ', '') if x == 'cicatrices' else SENOS_TEMAS[x] for x in temas]
        return _con_cierre('¡Claro! 💙\n\n' + '\n'.join(partes), history, mensaje)
    if p not in ('recomendar', 'procedimiento', 'duda'):
        return texto
    # Mensajes que tienen su propio cierre aprobado: no se tocan
    if re.search(r'(nombre completo|<<<NOTIFY|ya eres parte de #labelleza440|urgencias|l[ií]nea de emergencia|(asesora|coordinadora)[^\n]{0,50}ya tiene tus datos)', texto, re.I):
        return texto
    tiene_ficha = 'Por lo general es ideal para ti si' in texto
    # Describió algo y la IA reconoció el procedimiento (ej. "tetillas" → ginecomastia): va la ficha aprobada
    if p == 'duda' and not tiene_ficha and not _es_pregunta(mensaje or ''):
        clave = clave_de(texto)
        if clave and _titulo(clave).lower() not in '\n'.join(_textos_bot(history)).lower():
            p, paso = 'procedimiento', {'paso': 'procedimiento', 'clave': clave, 'intro_ia': True}
    if p in ('recomendar', 'procedimiento') and not tiene_ficha:
        clave = paso.get('clave') if p == 'procedimiento' else _clave_recomendada(texto, mensaje, paso.get('zona'))
        ficha = _ficha(clave) if clave else ''
        if ficha:
            intro = _quitar_cierres(texto)
            if (p == 'procedimiento' and not paso.get('intro_ia')) or len(intro) > 400:
                intro = '¡Excelente! 💙'
            # Preguntó el precio al nombrar la cirugía: primero el valor "desde", luego la ficha (antes se perdía)
            if pide_precio(mensaje) and bloque_precio([clave]):
                intro = bloque_precio([clave]) + '\n\nTe cuento un poco más de la cirugía:'
            texto = intro + '\n\n' + ficha
    cuerpo = _quitar_cierres(texto)
    if p == 'recomendar' and not re.search(r'asesora|coordinadora', cuerpo, re.I):
        cuerpo += '\n\n' + FRASE_ASESORA
    previos = '\n'.join(_textos_bot(history))
    # Preguntó el precio y se le dio un valor: una línea de financiación (una sola vez por conversación)
    if pide_precio(mensaje) and re.search(r'\$\s?\d', cuerpo) and 'Finanmed' not in cuerpo and 'Finanmed' not in previos:
        _es_promo = re.search(r'10 cupos|precio especial', cuerpo + previos, re.I)
        cuerpo += '\n\n' + (FINANCIACION_FINANMED if _es_promo else FINANCIACION)
    # Se mostró la ficha de un procedimiento con fotos en MedFiles: van 2 fotos de resultados después de la
    # información y antes del cierre (una sola vez por procedimiento). Si no hay fotos, process() quita la línea.
    if 'Por lo general es ideal para ti si' in cuerpo:
        from core.brain_cx import FOTO_PATRON
        # El procedimiento de ESA ficha (no clave_de: la ficha de la lipo menciona la abdominoplastia)
        c = next((k for k in FOTO_PATRON if _ficha(k) and _ficha(k)[:120] in cuerpo), None)
        if c and f'<<<FOTOS_ENVIADAS:{c}>>>' not in previos:
            return (cuerpo + '\n\n' + FOTOS_CON_FICHA + '\n\n' + f'<<<FOTOS:{c}>>>' + '\n\n'
                    + _cierre(cuerpo, history, mensaje)).strip()
    return _con_cierre(cuerpo, history, mensaje).strip()
