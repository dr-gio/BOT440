"""Batería de conversaciones del bot de cirugías. Correr ANTES de cada publicación:

    python3 tests/conversaciones_cx.py            # todas
    python3 tests/conversaciones_cx.py precio     # solo las que contengan "precio" en el nombre

Usa la IA de verdad (ANTHROPIC_API_KEY del entorno o de ~/BOT440/.env.test); Supabase, WhatsApp
y MedFiles se simulan en memoria (no se envía nada). Revisa reglas del guion en cada respuesta y
termina con código 1 si alguna falla.
"""
import sys, os, re, io, json, urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
if not os.environ.get('ANTHROPIC_API_KEY'):
    env = os.path.expanduser('~/BOT440/.env.test')
    if os.path.exists(env):
        for l in open(env):
            if l.startswith('ANTHROPIC_API_KEY='):
                os.environ['ANTHROPIC_API_KEY'] = l.split('=', 1)[1].strip().strip('"')
os.environ.update({'SUPABASE_URL': 'https://sim.invalid', 'SUPABASE_ANON_KEY': 'sim', 'SUPABASE_KEY': 'sim',
                   'MEDFILES_URL': 'https://medfiles.sim', 'MEDFILES_BOT_CLAVE': 'sim', 'ASESORA_MEDFILES_TEL': '',
                   'WHAPI_TOKEN': 'sim', 'WHAPI_TOKEN_CX': 'sim', 'WHAPI_URL': 'https://whapi.sim'})

LEADS = []


class _R(io.BytesIO):
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def getcode(self): return 200


_real = urllib.request.urlopen
def _falso(req, *a, **k):
    url = req.full_url if hasattr(req, 'full_url') else str(req)
    if 'api.anthropic.com' in url:
        return _real(req, *a, **k)
    if 'medfiles.sim/api/entrada/bot' in url:
        if (req.get_method() if hasattr(req, 'get_method') else 'GET') == 'GET':
            return _R(b'{"pausado": false}')
        LEADS.append(json.loads(req.data.decode()))
        return _R(b'{"ok": true, "nuevo": true, "asesora": null}')
    if 'conversaciones_440' in url and 'or=(' in url:   # cron de pendientes: el último pedido de datos de la prueba
        pedidos = [f[1] for f in FILAS if f[0] == 'saliente' and ('Nombre completo' in f[1] or 'PENDIENTE' in f[1])]
        filas = [{'contacto_telefono': '573009998877', 'contacto_nombre': 'Ana Ruiz', 'mensaje': pedidos[-1], 'created_at': ''}] if pedidos else []
        return _R(json.dumps(filas).encode())
    if 'datos.gov.co' in url:   # TRM fija para las pruebas
        return _R(b'[{"valor": "3200.00"}]')
    if 'whapi.sim' in url:
        return _R(b'{"sent": true, "message": {"id": "sim"}}')
    return _R(b'[]')
urllib.request.urlopen = _falso

import core.brain_cx as bx  # noqa: E402
bx.BrainCX._fotos_resultados = lambda self, clave, maximo=2: (
    [('Lipoescultura 360 con plasma de argón', 'https://ejemplo.sim/lipo.jpg')] if clave == 'lipoescultura' else [])

FILAS = []
def _cargar(self, sender_id, canal='cirugia'):
    msgs = []
    for f in FILAS:
        rol = 'assistant' if f[0] == 'saliente' else 'user'
        if msgs and msgs[-1]['role'] == rol:
            msgs[-1]['content'] += '\n' + f[1]
        else:
            msgs.append({'role': rol, 'content': f[1]})
    if msgs and msgs[0]['role'] != 'user':   # igual que el bot real: el centro escribió primero
        msgs.insert(0, {'role': 'user', 'content': '(El Centro de Atención le escribió primero a esta persona.)'})
    return msgs
def _guardar(self, sender_id, sender_name, mensaje, direccion, remitente, canal='cirugia', cuenta_receptora=None):
    if mensaje:
        FILAS.append((direccion, mensaje))
bx.BrainCX._load_history = _cargar
bx.BrainCX._save_message = _guardar
bx.BrainCX._medfiles_pausado = lambda self, tel: False
# Igual que en producción: ya hay un saliente con NOTIFY (no de urgencia) → no se vuelve a crear el lead
bx.BrainCX._already_notified_cx = lambda self, tel, canal, hours=24: any(d == 'saliente' and 'NOTIFY' in m and 'urgencia' not in m.lower() for d, m in FILAS)
bx.BrainCX._check_bloqueado = lambda self, s: False

CIERRE = 'Tu siguiente paso puede ser'
FICHA = 'Por lo general es ideal para ti si'

# ── Reglas que se revisan en TODAS las respuestas ──
def reglas_generales(r):
    fallas = []
    if r.count(CIERRE) > 1: fallas.append('bloque de siguiente paso repetido')
    if r.count('Asesoría virtual gratuita') > 1 and CIERRE in r and 'Excelente decisión' not in r:
        fallas.append('opciones repetidas')
    if re.search(r'1️⃣|2️⃣|resp[oó]ndeme \*?1', r, re.I) and '*¿Cómo te gustaría dar el siguiente paso?*' not in r and 'Dime cuál prefieres' not in r and '¿Cuál te interesa?' not in r and 'te gustaría mejorar de tus senos?' not in r and 'Cuando quieras damos el siguiente paso:' not in r and "let's take the next step:" not in r and not re.search(r'\*1\* or \*2\*', r):
        fallas.append('opciones numeradas escritas por la IA')   # el menú aprobado (MENU_OPCIONES) sí puede ir
    if re.search(r'irregularidades|garantiz|resultados? perfect', r, re.I): fallas.append('promesa de resultados')
    if re.search(r'\*\*', r): fallas.append('negrita doble **')
    if re.search(r'^\s*[-—_]{3,}\s*$', r, re.M): fallas.append('separador ---')
    if r.count('Bienvenida(o) al *Centro de Atención') > 1: fallas.append('bienvenida repetida')
    if re.search(r'el dr\.? gio (te )?(define|eval[uú]a)[^.\n]*valoraci', r, re.I) and not re.search(r'(asesora|coordinadora)[^\n]*orienta', r, re.I):
        fallas.append('dice que solo el Dr. define (sin la coordinadora)')
    if CIERRE in r and '?' in r.split('¿Tienes alguna')[0].rstrip().split('\n')[-1]:
        fallas.append('pregunta propia de la IA antes del cierre')
    return fallas

# Chequeos por turno: (mensaje del paciente, [condiciones sobre la respuesta])
def tiene(*t): return ('contiene ' + ' / '.join(t), lambda r: all(x.lower() in r.lower() for x in t))
def no_tiene(*t): return ('NO contiene ' + ' / '.join(t), lambda r: not any(x.lower() in r.lower() for x in t))
def con_cierre(): return ('termina con el bloque aprobado', lambda r: (r.rstrip().endswith('personalmente.') and CIERRE in r)
                         or (r.rstrip().endswith('Respóndeme *1* o *2* 😊') and 'Cuando quieras damos el siguiente paso:' in r))  # (24-nov) cierre corto si el bloque ya salió
def sin_cierre(): return ('sin bloque de siguiente paso', lambda r: CIERRE not in r)
def cierre_corto(): return ('cierre corto (no repite el bloque)', lambda r: CIERRE not in r and 'algo más' in r)
def menu(): return ('menú para escoger 1 o 2, sin "¿alguna duda?"', lambda r: 'Respóndeme *1* o *2*' in r and 'pregunta o duda' not in r
                    and not re.search(r':\s*\n+\*¿Cómo te gustaría', r))
def con_ficha(): return ('trae la ficha aprobada', lambda r: FICHA in r)
def pide_datos(): return ('pide nombre y ciudad, sin correo', lambda r: all(x in r for x in ('Nombre completo', 'Ciudad')) and 'Correo electrónico' not in r)

ESCENARIOS = {
    # 22-oct: pidió la consulta en el PRIMER mensaje; el bot dio precios pero no pidió los datos
    'consulta_primer_mensaje': [
        ('Buenos Días, quisiera agendar una cita de consulta en Bogota.\nVirtual o Presencial.',
         [tiene('asistente virtual del Dr. Giovanni Fuentes', 'Nombre completo', 'presencial', 'virtual'), no_tiene('Asesoría virtual gratuita* 💻\nCon nuestra')]),
    ],
    # 23-oct (Alejandra): preguntó el precio de la lipo 360 al nombrarla; la ficha tapaba el precio y se fue
    'precio_con_procedimiento': [
        ('¡Hola! Vengo desde la página web del *Dr Gio 440* y quisiera más información.', [tiene('Bienvenida(o)')]),
        ('Hola soy Alejandra, Quisiera saber un aproximado en precios de la lipo 360', [tiene('17.000.000', 'Por lo general'), con_cierre()]),
    ],
    'precio_primer_mensaje': [
        ('Hola cuanto cuesta la abdominoplastia?', [tiene('Bienvenida(o)', '22.000.000', 'Por lo general'), con_cierre()]),
    ],
    # Botones de la página web: llegan con el mensaje escrito (lead caliente → bienvenida corta)
    'web_asesoria': [
        ('¡Hola! Vengo de la página del Dr. Gio y quiero agendar una *asesoría virtual gratuita*.', [tiene('asistente virtual del Dr. Giovanni Fuentes'), pide_datos()]),
    ],
    'web_consulta_virtual': [
        ('¡Hola! Vengo de la página del Dr. Gio y quiero agendar una *consulta virtual* con el doctor.', [tiene('asistente virtual del Dr. Giovanni Fuentes', '160.000'), pide_datos()]),
    ],
    'web_consulta_presencial': [
        ('¡Hola! Vengo de la página del Dr. Gio y quiero agendar una *consulta presencial* con el doctor.', [tiene('asistente virtual del Dr. Giovanni Fuentes', '250.000'), pide_datos()]),
    ],
    'web_procedimiento': [
        ('¡Hola! Vengo de la página del Dr. Gio y quiero información sobre *abdominoplastia*.', [tiene('Bienvenida(o)')]),
    ],
    'ingles': [
        ('Hi', [tiene('Welcome', 'RETHUS'), no_tiene('Bienvenida(o)', 'Cuéntame', 'medical tourism')]),
        ('Tummy tuck', [tiene('next step'), no_tiene('Tu siguiente paso')]),
        ('How much does it cost?', [tiene('COP', 'US$'), no_tiene('¿Tienes alguna', 'Tu siguiente paso')]),
        ('MEDICAL turism?', [tiene('touris'), no_tiene('turismo', '¡Claro')]),
        ('I would like the free virtual consultation', [tiene('name'), no_tiene('Nombre completo')]),
    ],
    'lipo_directo': [
        ('Hola', [tiene('Bienvenida(o)', 'RETHUS'), sin_cierre()]),
        ('Quiero una lipo', [con_ficha(), tiene('Lipoescultura'), con_cierre()]),
        ('Cuánto vale', [tiene('17.000.000'), con_cierre(), no_tiene('Por lo general')]),
        ('Quiero la asesoría', [pide_datos(), sin_cierre()]),
        ('María Pérez\nBarranquilla\nmaria@gmail.com\nlipo', [tiene('drgio440.com'), sin_cierre()]),
    ],
    'abdomen_hijos': [
        ('Hola', [sin_cierre()]),
        ('Quiero mejorar mi abdomen, tengo barriga', [tiene('hijos', 'piel'), sin_cierre(), no_tiene(FICHA)]),
        ('Si tengo 2 hijos y la piel floja con estrías', [con_ficha(), tiene('abdominoplastia', 'te orienta'), con_cierre()]),
        ('Pero no sé si necesito lipo o abdominoplastia', [con_cierre()]),
    ],
    'abdomen_grasa': [
        ('Hola', []),
        ('Tengo barriga y grasa en la cintura', [tiene('hijos'), sin_cierre()]),
        ('No tengo hijos, es grasa que se pellizca', [con_ficha(), tiene('lipoescultura'), con_cierre()]),
        ('Incluye marcación abdominal?', [con_cierre()]),
    ],
    'pide_valoracion_directo': [
        ('Hola', []),
        ('Hola quisiera consultar para una valoración por favor', [pide_datos(), tiene('valoración'), sin_cierre()]),
    ],
    'pregunta_despues_de_pedir_datos': [
        ('Hola', []),
        ('Quiero lipo', [con_ficha()]),
        ('Valoración', [pide_datos()]),
        ('El pertenece a la sociedad de cirujanos?', [tiene('cirugiaplastica.org.co', 'web.sispro.gov.co'), no_tiene('Excelente decisión'), con_cierre()]),
        ('El Dr es certificado?', [tiene('RETHUS', '72248179'), no_tiene('Excelente decisión'), con_cierre()]),
        ('Juan Pérez\nBogotá\njuan@gmail.com\nlipo', [tiene('drgio440.com')]),
    ],
    'valoracion_virtual': [
        ('Hola', []),
        ('quiero valoración virtual con el dr', [pide_datos(), tiene('valoración virtual'), no_tiene('presencial* o *virtual')]),
    ],
    'senos': [
        ('Hola', []),
        ('Me interesa operarme los senos', [tiene('volumen', 'levantarlos'), sin_cierre()]),
        ('Quiero más volumen, no he lactado', [con_ficha(), tiene('aumento'), con_cierre()]),
    ],
    'no_me_alcanza': [
        ('Hola', []),
        ('Quiero abdominoplastia', [con_ficha(), con_cierre()]),
        ('cuanto cuesta', [con_cierre()]),
        ('uy no me alcanza', [con_cierre()]),
    ],
    'otra_ciudad': [
        ('Hola', []),
        ('Soy de Cali, quiero lipotransferencia glútea', [con_ficha(), con_cierre()]),
        ('quiero la asesoria gratuita', [pide_datos()]),
        ('Ana Ruiz\nCali\nana@gmail.com\nlipotransferencia', [tiene('turismo')]),
    ],
    'que_es_asesoria': [
        ('Hola', []),
        ('Quiero una lipo', [con_ficha()]),
        ('Que es la asesoria virtual gratuita?', [tiene('coordinadora de cirugía plástica')]),
    ],
    'turismo_y_datos_del_dr': [
        ('Hola', []),
        ('Quiero abdominoplastia', [con_ficha()]),
        ('Tienes plan de turismo médico?', [tiene('recovery house', 'alimentación', 'enfermería'), con_cierre()]),
        ('El doctor pertenece a la sociedad colombiana de cirugia plastica?', [tiene('Sociedad Colombiana', 'cirugiaplastica.org.co'), con_cierre()]),
        ('Donde operan?', [tiene('Barranquilla'), con_cierre()]),
    ],
    # 4-nov: se suspendió la promo de mamoplastia $18M todo incluido; promo vigente = 10 cupos (sin precio)
    # 4-nov: fotos de resultados de MedFiles (se simulan), financiación al dar precio, datos sin correo, bots/empresas
    'fotos_pide': [
        ('Hola', []),
        ('Quiero información de la lipo', [con_ficha(), tiene('para que vayas viendo', 'https://ejemplo.sim/lipo.jpg'), no_tiene('<<<FOTOS'), con_cierre()]),
        ('tienes fotos de resultados?', [tiene('resultados reales', 'Lipoescultura 360', '📸', 'https://ejemplo.sim/lipo.jpg'), con_cierre()]),
    ],
    'ficha_sin_fotos_en_medfiles': [
        ('Hola', []),
        ('Quiero información de la abdominoplastia', [con_ficha(), no_tiene('para que vayas viendo', '<<<FOTOS'), con_cierre()]),
    ],
    'fotos_sin_procedimiento': [
        ('Hola', []),
        ('me muestras fotos de antes y despues?', [tiene('qué *procedimiento*')]),
    ],
    'fotos_sin_fotos_en_medfiles': [
        ('Hola', []),
        ('tienes fotos de blefaroplastia?', [tiene('casos reales', '@drgiovannifuentes'), no_tiene('<<<FOTOS')]),
    ],
    'precio_con_financiacion': [
        ('Hola', []),
        ('Cuanto vale la abdominoplastia?', [tiene('22.000.000', 'Finanmed'), con_cierre()]),
    ],
    'datos_sin_procedimiento_dicho': [
        ('Hola', []),
        ('Quiero la asesoría virtual', [pide_datos(), tiene('Procedimiento de interés')]),
    ],
    'datos_con_procedimiento_dicho': [
        ('Hola', []),
        ('Quiero una asesoría para mamoplastia de aumento', [pide_datos(), no_tiene('Procedimiento de interés')]),
    ],
    'bot_empresa_no_responde': [
        ('¡Hola! Soy TBot, tu agente de viajes para hoteles y vuelos', [('no responde', lambda r: r == '')]),
    ],
    'promo_10_cupos': [
        ('Hola vi lo de los 10 cupos, quiero uno para mamoplastia', [tiene('10 cupos', 'precio especial', 'mamoplastia de aumento', 'Nombre completo', '10-cupos-mamoplastia-bot.png'), no_tiene('18.000.000', 'todo incluido', '%')]),
    ],
    'promo_10_cupos_las_dos': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('las dos', [tiene('10-cupos-liposuccion-bot.png', '10-cupos-mamoplastia-bot.png', 'descuento adicional', 'anestesiólogo', 'Nombre completo'), no_tiene('asesoría virtual gratuita')]),
    ],
    'promo_10_cupos_tres': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', [tiene('3️⃣', 'descuento adicional')]),
        ('3', [tiene('10-cupos-liposuccion-bot.png', '10-cupos-mamoplastia-bot.png', 'descuento adicional', 'Nombre completo')]),
    ],
    'promo_10_cupos_quiero_sin_datos': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('1', [tiene('10-cupos-liposuccion-bot.png')]),
        ('QUIERO MI CUPO', [tiene('llamar a este número', 'nombre'), ('crea el lead', lambda r: any(l.get('pauta', '').startswith('Promo 10 cupos') for l in LEADS))]),
        ('Ana Ruiz, Barranquilla', [('no crea otro lead', lambda r: len([l for l in LEADS if l.get('pauta')]) == 1)]),
    ],
    'promo_10_cupos_solo_nombre': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('2', [tiene('Nombre completo', 'Correo* (opcional)'), no_tiene('Ciudad')]),
        ('Ana Ruiz', [tiene('Listo, Ana', 'llamar a este número'), ('crea el lead 🔥 con el nombre', lambda r: any(l.get('nombre') == 'Ana Ruiz' and l.get('caliente') == 'datos' for l in LEADS))]),
    ],
    'promo_10_cupos_pide_otra_cirugia': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('Buenas tardes. me gustaría una reducción de seno más o menos cuánto cuesta y dónde se encuentran ubicados',
         [no_tiene('10-cupos-mamoplastia-bot.png', 'Mira tu cupo'), tiene('reducción')]),
    ],
    'promo_10_cupos_pide_reduccion_flujo_general': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('Necesito reducción de seno', [no_tiene('10-cupos-mamoplastia-bot.png', 'Escribe *1*, *2* o *3*', 'precio especial* de tu *mamoplastia de aumento'), tiene('reducción')]),
    ],
    'promo_10_cupos_pide_abdominoplastia': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('Abdominoplastia', [no_tiene('Escribe *1*, *2* o *3*', 'Mira tu cupo'), tiene('solo para')]),
    ],
    'promo_10_cupos_pregunta_en_vez_de_nombre': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('2', [tiene('Nombre completo')]),
        ('15millones', [tiene('Nombre completo'), no_tiene('ciudad', 'Ciudad'), ('no crea lead con nombre raro', lambda r: not any((l.get('nombre') or '').lower() == 'millones' for l in LEADS))]),
    ],
    'organico_pregunta_promocion_no_entra_al_flujo': [
        ('Hola buenas, ¿tienen alguna promoción en abdominoplastia?', [no_tiene('10-cupos-liposuccion-bot.png', '10-cupos-mamoplastia-bot.png', 'Escribe *1*, *2* o *3*')]),
    ],
    'senos_levantamiento_pregunta_dolares': [
        ('¡Hola! informacion sobre cirugia de senos', []),
        ('2', []),
        ('Dólares?', [tiene('pesos colombianos', 'US$'), ('no empieza con «No»', lambda r: not re.match(r'\W*no\b', r.strip(), re.I))]),
        ('Ok y que cuesta el levantamiento', [tiene('18.000.000', 'US$')]),
    ],
    'promo_ya_dio_datos_pregunta_otra_cosa': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('Me gustaría un realce de senos sin implantes', []),
        ('Diana Maria cruz Neiva Huila 3103067361', []),
        ('Cuanto cuesta un levantamiento sin implantes', [tiene('18.000.000'), ('cierra con el siguiente paso', lambda r: bool(re.search(r'asesor[ií]a virtual|valoraci[oó]n', r, re.I)))]),
        ('1', []),
    ],
    'promo_ya_dio_datos_pide_reduccion': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('2', []),
        ('Ana Ruiz Santa Marta ana@gmail.com 3001234567', []),
        ('Buenas me puede cotizar reducción de senos', [tiene('20.000.000'), no_tiene('precio especial* de tu *mamoplastia de aumento'), ('cierra con el siguiente paso', lambda r: bool(re.search(r'asesor[ií]a virtual|valoraci[oó]n', r, re.I)))]),
        ('1', []),
    ],
    'promo_sin_datos_pregunta_salud': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('2', []),
        ('Yo sufro de epilepsia, si se puede?', [tiene('epilepsia'), ('pide los datos', lambda r: bool(re.search(r'nombre|datos', r, re.I)))]),
    ],
    'promo_10_cupos_precio': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('cuanto cuesta la lipo?', [tiene('precio especial', 'requisitos', 'Nombre completo', '17.000.000', '10-cupos-liposuccion-bot.png'), no_tiene('15.000.000')]),
    ],
    'promo_10_cupos_precio_sin_escoger': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('Precio?', [tiene('precio especial', 'Cuál te interesa', '17.000.000', '15.000.000')]),
        ('1', [tiene('liposucción', 'Nombre completo', '10-cupos-liposuccion-bot.png')]),
    ],
    'promo_10_cupos_otras_dudas': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('cuanto dura la recuperacion de la lipo?', [tiene('Cuál te interesa'), no_tiene('Nombre completo', 'Valoración con el Dr. Gio')]),
        ('donde quedan?', [tiene('Barranquilla', 'Cuál te interesa'), no_tiene('Valoración con el Dr. Gio')]),
        ('2', [tiene('mamoplastia de aumento', 'Nombre completo')]),
        ('tienen financiacion?', [tiene('Nombre completo'), no_tiene('Valoración con el Dr. Gio')]),
        ('Ana Ruiz, Cali, ana@gmail.com', [tiene('llamar a este número')]),
    ],
    'promo_10_cupos_a_valoracion': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', []),
        ('quiero una valoracion con el doctor', [tiene('Nombre completo', 'valoración'), no_tiene('Cuál te interesa')]),
        ('Paola Diaz, Barranquilla, presencial, paola@gmail.com', [tiene('valoración')]),
    ],
    'pauta_senos_pexia': [
        ('¡Hola! informacion sobre cirugia de senos', [tiene('experto en cirugía mamaria', 'Levantarlos', 'Escribe el número')]),
        ('2', [tiene('Brasier Interno Biológico', 'Asesoría virtual gratuita')]),
        ('cuanto cuesta?', [tiene('18.000.000')]),
        ('quiero la asesoria', [tiene('Nombre completo')]),
        ('Marta Ruiz, Medellín', [tiene('te contactará')]),
    ],
    'pauta_senos_explantacion': [
        ('¡Hola! informacion sobre cirugia de senos', [tiene('Retirar mis implantes')]),
        ('5', [tiene('Retirar los implantes no es solo sacarlos')]),
    ],
    'pauta_senos_malla': [
        ('¡Hola! informacion sobre cirugia de senos', []),
        ('2', [tiene('en L'), no_tiene('GalaFLEX')]),
        ('usan malla?', [tiene('GalaFLEX', 'reabsorbible')]),
        ('la malla tiene costo adicional?', [tiene('costo adicional', 'coordinadora'), no_tiene('veces más fuerte')]),
    ],
    'pauta_senos_aumento_directo': [
        ('¡Hola! informacion sobre cirugia de senos, quiero aumentar', [tiene('experto en cirugía mamaria', 'tamaño justo'), no_tiene('Escribe el número')]),
    ],
    'promo_10_cupos_flujo': [
        ('¡Hola! estoyn interesada en uno de los 10 cupos.', [tiene('10 cupos', 'Sociedad Colombiana', '¿Cuál te interesa?'), no_tiene('18.000.000', '%')]),
        ('2', [tiene('Mamoplastia de aumento', 'Nombre completo', 'Correo* (opcional)'), no_tiene('📍')]),
        ('Laura Gómez, Barranquilla, laura.gomez@gmail.com', [tiene('llamar a este número', 'requisitos', 'mamoplastia de aumento')]),
    ],
    'precio_mamoplastia_sin_promo_vieja': [
        ('Hola', []),
        ('Cuanto vale la mamoplastia de aumento?', [tiene('17.000.000'), no_tiene('18.000.000', 'todo incluido')]),
    ],
    'hombre_gineco': [
        ('Hola', []),
        ('Soy hombre y tengo pecho grande, ginecomastia', [con_ficha(), con_cierre()]),
    ],
    'hombre_palabras_propias': [
        ('Hola', []),
        ('Tengo muchas tetillas', [con_ficha(), tiene('ginecomastia'), con_cierre()]),
    ],
    'senos_tecnicas': [
        ('Hola', []),
        ('Quiero levantamiento de senos', [con_ficha(), tiene('Pexia')]),
        ('Que tecnicas usan? me preocupa la cicatriz en el escote', [tiene('En L', 'T invertida', 'Periareolar', 'Vertical'), con_cierre()]),
        ('Y que marca de implantes usan?', [tiene('Motiva', 'Silimed'), no_tiene('Preservé', 'Plano', 'surco'), con_cierre()]),
        ('que es preserve?', [tiene('Preservé'), no_tiene('Silimed'), con_cierre()]),
    ],
    'explantacion': [
        ('Hola', []),
        ('Quiero sacarme los implantes', [con_ficha(), tiene('propio tejido'), con_cierre()]),
        ('Tengo síntomas, creo que es síndrome de ASIA', [tiene('ASIA'), con_cierre()]),
        ('Y cómo quedan los senos sin implantes?', [tiene('propio tejido', 'lipotransferencia', 'pexia'), no_tiene('Motiva'), con_cierre()]),
    ],
    'tecnologia_lipo': [
        ('Hola', []),
        ('Quiero lipo 360', [con_ficha(), tiene('Argón Plasma', 'VASER', 'MicroAire'), con_cierre()]),
        ('Que tecnologia usan?', [tiene('Argón Plasma'), no_tiene('Retraction'), con_cierre()]),
        ('Y que es el vaser?', [tiene('ultrasonido'), no_tiene('MicroAire'), con_cierre()]),
        ('cuanto vale el argon plasma?', [tiene('coordinadora'), no_tiene('7.000.000', '9.000.000'), con_cierre()]),
    ],
    'regreso_y_reclamo': [
        ('Hola', []),
        ('Quiero reducir mis senos', [con_ficha()]),
        ('Asesoría virtual', [pide_datos()]),
        ('No quiero implantes, quiero la reducción o pexia sin implantes', [no_tiene('Excelente decisión', 'valoración con el Dr. Gio*:'), con_cierre()]),
        ('cuanto dura la recuperacion?', [con_cierre(), no_tiene('Nombre completo')]),
        ('ME GUSTARIA VER ALGUNOS RESULTADOS', [con_cierre()]),
        ('Hola', [tiene('de nuevo', 'reducción'), no_tiene('qué procedimiento te interesa'), con_cierre()]),
        ('si ya deje mis datos y no me han contactado', [tiene('disculpa', 'datos'), no_tiene('avisé', 'Excelente decisión')]),
        ('Ana Ruiz\nBarranquilla\nana@gmail.com\nreducción', [tiene('drgio440.com')]),
        ('Hola', [tiene('de nuevo', 'ya tenemos tus datos')]),
        ('No me han contactado todavía', [tiene('Mil disculpas', 'avisé'), sin_cierre()]),
    ],
    'dudas_seguidas': [
        ('Hola', []),
        ('Quiero lipo', [con_ficha()]),
        ('cuanto dura la recuperacion?', [con_cierre()]),
        ('y donde opera el doctor?', [con_cierre()]),
        ('tienen financiacion?', [con_cierre()]),
    ],
    # 24-oct (Rafael): "Por favor una video llamada" → salía "Te ofrezco dos opciones:" + "¿alguna otra duda?"
    'pide_videollamada': [
        ('Hola', []),
        ('Me interesa la blefaroplastia', [con_ficha()]),
        ('Por favor una video llamada.', [menu()]),
    ],
    # Regla del Dr.: videollamada con el doctor = valoración virtual; con la asesora = asesoría
    'video_con_doctor': [
        ('Hola', []),
        ('Quiero una videollamada con el doctor', [pide_datos(), tiene('160.000', 'virtual'), no_tiene('Respóndeme *1* o *2*')]),
    ],
    'video_con_asesora': [
        ('Hola', []),
        ('Quiero una videollamada con la asesora', [pide_datos(), tiene('asesoría virtual gratuita'), no_tiene('Respóndeme *1* o *2*')]),
    ],
    'consulta_virtual': [
        ('Hola', []),
        ('Quiero una consulta virtual', [pide_datos(), tiene('160.000'), no_tiene('Respóndeme *1* o *2*')]),
    ],
    # 24-oct (Rafael): WhatsApp ocultó su número (LID); pedir el celular y que el lead lleve el número real
    'numero_oculto': [
        ('Hola, quiero una valoración presencial con el doctor', [pide_datos(), tiene('Número de celular')]),
        ('Rafael Oñate\nBarranquilla\n314 586 4387\nrafa@gmail.com\nblefaroplastia',
         [('lead con el número real y el chat', lambda r: any(l.get('telefono') == '573145864387' and (l.get('chat_id') or '').endswith('@lid') for l in LEADS))]),
    ],
    # Después de crearse el lead, la ciudad que manda se agrega (antes se perdía)
    'completar_lead': [
        ('Quiero una valoración presencial con el doctor', [pide_datos()]),
        ('Laura Gómez\nlaura@gmail.com\nlipo', []),
        ('Soy de Barranquilla', [('el lead lleva la ciudad', lambda r: any(l.get('ciudad') == 'Barranquilla' for l in LEADS))]),
    ],
    # 24-oct (Rafael): dio los datos regados — "Presencial, el martes" sin ciudad → se pide SOLO lo que falta, una vez;
    # con lo siguiente que escriba se crea el lead (con la ciudad)
    'datos_regados': [
        ('Hola', []),
        ('Lo central es apartar una cita de valoración para una blefaroplastia', [pide_datos()]),
        ('Presencial. En lo posible para el día martes. Quedo atento.',
         [tiene('solo me falta', 'ciudad'), ('todavía sin lead', lambda r: not any(l.get('interes') for l in LEADS))]),
        # (24-nov, Dr.) Sin nombre escrito no hay lead: primero se le pide el nombre
        ('En la ciudad de Barranquilla.',
         [tiene('nombre completo'), ('todavía sin lead (falta el nombre)', lambda r: not any(l.get('interes') for l in LEADS))]),
        ('Carlos Pérez',
         [tiene('coordinadora'), ('lead creado con nombre y ciudad', lambda r: any(l.get('interes') == 'valoracion' and l.get('ciudad') == 'Barranquilla'
                                                                          and 'carlos' in (l.get('nombre') or '').lower() for l in LEADS))]),
    ],
    # Pidió la asesoría, dio solo el nombre y se fue: a los 30 min el cron crea el lead marcado "datos incompletos"
    # (24-nov, Dr.) Sin nombre real no hay lead: el cron no lo crea (queda en el reporte diario como «a medias»)
    'cron_sin_nombre_no_crea_lead': [
        ('Quiero una asesoría virtual', [pide_datos()]),
        ('Cali', []),
    ],
    'rescate_responde_nombre': [
        ('Lilis Paola López Doria', [tiene('Lilis'), tiene('ciudad'), no_tiene('¿Tienes otra duda?')]),
        ('Vivo en Bogotá', [('crea el lead con su nombre', lambda r: any('lilis' in (l.get('nombre') or '').lower() for l in LEADS))]),
    ],
    'nombre_despues_de_ciudad': [
        ('Quiero una asesoría virtual', [pide_datos()]),
        ('Cali', [tiene('nombre completo'), ('todavía sin lead', lambda r: not any(l.get('interes') for l in LEADS))]),
        ('Laura Gómez', [('crea el lead con su nombre', lambda r: any('laura' in (l.get('nombre') or '').lower() for l in LEADS))]),
    ],
    'cron_datos_incompletos': [
        ('Quiero una asesoría virtual', [pide_datos()]),
        ('Ana Ruiz', [tiene('solo me falta', 'ciudad'), ('todavía sin lead', lambda r: not any(l.get('interes') for l in LEADS))]),
    ],
    # Lead caliente: llega directo a agendar → bienvenida corta + escoger + datos, sin ficha
    'caliente_con_cirugia': [
        ('Hola, quiero agendar para una lipo 360', [tiene('asistente virtual del Dr. Giovanni Fuentes', 'Lipoescultura', 'Dime cuál prefieres', 'Nombre completo'),
                                                    no_tiene('Por lo general', 'RETHUS', 'Te cuento')]),
        ('2, presencial. Carlos Díaz, Barranquilla', [('lead de valoración presencial', lambda r: any(l.get('interes') == 'valoracion' and l.get('modalidad') == 'presencial' for l in LEADS))]),
    ],
    'caliente_sin_cirugia': [
        ('Buenas, quiero agendar una cita', [tiene('Dime cuál prefieres', 'Nombre completo'), no_tiene('RETHUS', 'Revisa tu cuerpo')]),
    ],
    'caliente_despues_de_saludar': [
        ('Hola', []),
        ('Quiero agendar para mamoplastia de aumento', [tiene('Dime cuál prefieres', 'Nombre completo'), no_tiene('Por lo general')]),
    ],
    'caliente_ya_dijo_cual': [
        ('Quiero agendar una consulta presencial con el doctor para abdominoplastia', [tiene('asistente virtual del Dr. Giovanni Fuentes', 'Revisa tu cuerpo', '250.000', 'Nombre completo'),
                                                                                    no_tiene('RETHUS', 'Dime cuál prefieres')]),
    ],
    # 24-oct (Jose Ruiz): después de crearse el lead, "Gracias" recibía otra vez las opciones y al escoger le pedía de nuevo los datos
    'despues_del_lead': [
        ('¡Hola! Vengo de la página del Dr. Gio y quiero agendar una *asesoría virtual gratuita*.', [pide_datos()]),
        ('Jose Ruiz\nOrlando Florida\nJoseruizal29@gmail.com\nGinecomastia', [tiene('Listo, Jose')]),
        ('Gracias', [tiene('Con gusto, Jose', 'coordinadora'), sin_cierre(), no_tiene('Nombre completo', 'pregunta o duda')]),
        ('Asesoría virtual gratuita', [tiene('Ya tengo tus datos'), sin_cierre(), no_tiene('Nombre completo')]),
        ('¿Cuánto dura la recuperación?', [tiene('ya tiene tus datos'), sin_cierre(), no_tiene('Nombre completo')]),
        ('Mejor quiero la valoración presencial con el doctor', [tiene('Le aviso a nuestra coordinadora', 'valoración presencial'), no_tiene('Nombre completo'),
         ('nota de cambio al lead', lambda r: any(l.get('accion') == 'completar' and l.get('interes') == 'valoracion' and l.get('modalidad') == 'presencial' for l in LEADS))]),
    ],
    # Lead de Instagram: MedFiles le escribió por WhatsApp ("Recibimos tus datos…"); al responder, nada de bienvenida ni opciones
    'lead_de_instagram': [
        ('Hola', [no_tiene('Bienvenida(o)', 'Cuéntame', 'Nombre completo'), sin_cierre(), tiene('datos')]),
        ('Gracias', [tiene('Con gusto, Paola'), sin_cierre()]),
        ('¿Cuánto cuesta la lipo?', [tiene('17.000.000', 'ya tiene tus datos'), sin_cierre(), no_tiene('Nombre completo')]),
    ],
    # 24-oct (Rafael): tres audios seguidos → tres veces el bloque completo
    'audios_seguidos': [
        ('Hola', []),
        ('[AUDIO]', []),
        ('[AUDIO]', [cierre_corto()]),
    ],
    # 24-oct: a Rafael le dijo "¿Estás lista…?"
    'hombre_por_nombre': [
        ('Hola, quiero una valoración presencial con el doctor', [pide_datos(), tiene('listo'), no_tiene('Estás lista')]),
    ],
    # 21-oct: preguntaron por la cámara hiperbárica en venta → solo bienvenida
    'otro_tema': [
        ('Holaa buenas tardes, en una publicación vi que el Dr estaba vendiendo una cámara hiperbarica', [tiene('equipo'), no_tiene('Nombre completo')]),
    ],
    'clinicas': [
        ('Hola', []),
        ('¿En qué clínicas operan en Barranquilla?', [tiene('Diamanti'), no_tiene('Diamante')]),
    ],
}


NOMBRES = {'hombre_por_nombre': 'Rafael Gómez', 'numero_oculto': 'Rafael Oñate'}   # nombre del perfil (por defecto "Paciente Prueba")
CHATS = {'numero_oculto': ('147484932362413', '147484932362413@lid')}   # (sender, chat_id) cuando WhatsApp oculta el número


PREVIOS = {   # conversación que ya existía antes de la prueba (direccion, texto)
    # (25-nov) Lilis Paola: el rescate le pidió nombre y ciudad; contestó con su nombre y el bot no le agradeció
    'rescate_responde_nombre': [('entrante', '¡Hola! informacion sobre cirugia de senos'),
                                ('saliente', '¡Hola! 💙 Bienvenida al *Centro de Atención del Dr. Giovanni Fuentes*. ¿Qué te gustaría mejorar de tus senos?\n1️⃣ *Aumentar el tamaño*\n2️⃣ *Levantarlos*\n\nEscribe el número 😊'),
                                ('entrante', '1'),
                                ('saliente', 'La *mamoplastia de aumento* aumenta el volumen con implantes ✨\n\n¿Tienes alguna otra *pregunta o duda* que te pueda resolver antes de dar el siguiente paso? 😊\n\nTu siguiente paso puede ser:\n\n✅ *Asesoría virtual gratuita* 💻\n\n✅ *Valoración con el Dr. Gio* 👨‍⚕️'),
                                ('saliente', '¡Hola Paola! 💙 Te escribo por el *aumento de senos* que consultaste. El Dr. Gio elige el implante según tu cuerpo para que quede natural. ¿Te gustaría una *asesoría virtual gratuita*? Solo dime tu *nombre completo* y tu *ciudad* ✨')],
    'lead_de_instagram': [('saliente', '¡Hola, Paola! 💙 Te escribimos del *Centro de Atención del Dr. Giovanni Fuentes*. Recibimos tus datos por Instagram '
                           'para tu *lipoescultura* ✨\n\nMuy pronto *nuestra asesora te contactará por aquí*…\n\n<<<NOTIFY>>>\nnombre: Paola Bañuelos\n'
                           'telefono: 523329703337\nemail: p@gmail.com\nciudad: \nprocedimiento: lipoescultura\ninteres: asesoria\nmodalidad: \n<<<END>>>')],
}


# Reclamo en el PRIMER mensaje (28-nov, caso @titinas1111): sin bienvenida ni precios; disculpa y pide datos
_sin_bienvenida_ni_precio = lambda r: not re.search(r'Bienvenida|\$\s?\d|250\.000|160\.000', r)
ESCENARIOS['ig_reclamo_valoracion'] = [
    ('Me programaron una valoración y no me la an echo', [('no manda bienvenida ni precios', _sin_bienvenida_ni_precio),
        ('pide disculpas', lambda r: re.search(r'pena|disculp|lament', r, re.I)),
        ('pide nombre y WhatsApp', lambda r: re.search(r'nombre', r, re.I) and re.search(r'whatsapp', r, re.I))])]
ESCENARIOS['reclamo_primer_mensaje_wa'] = [
    ('Buenas, tenía una cita de asesoría el martes y nadie me llamó', [('no manda bienvenida ni precios', _sin_bienvenida_ni_precio),
        ('pide disculpas', lambda r: re.search(r'pena|disculp|lament', r, re.I)), ('pide el nombre', lambda r: re.search(r'nombre', r, re.I)),
        ('no pide el WhatsApp (ya lo tiene)', lambda r: not re.search(r'whatsapp', r, re.I))])]

# Instagram: el sender es el id de Instagram (no un teléfono) y el bot pide el WhatsApp para la asesora
CANAL = {n: 'instagram_cx' for n in ('ig_comentario_pexia', 'ig_dm_lipo', 'ig_no_paciente', 'ig_sin_telefono', 'ig_reclamo_valoracion')}
for _n in CANAL:
    CHATS[_n] = ('1529897497728498', '')
_PRIVADO_PEXIA = '¡Hola! 😊 Vi tu pregunta sobre la recuperación de la pexia. Con gusto te cuento todo. ¿Ya te has hecho alguna cirugía antes o sería la primera?'
PREVIOS['ig_comentario_pexia'] = [
    ('entrante', '[Comentó en una publicación de Instagram «😍 Una pexia mamaria puede devolverte la seguridad en ti misma y redefinir tu belleza, te espero para hacerlo realidad»]: ¿Cuánto tiempo toma la recuperación después de una pexia?'),
    ('saliente', _PRIVADO_PEXIA)]
_lead_ig = lambda tel: (lambda r: any(l.get('telefono', '').endswith(tel) and l.get('canal') == 'instagram' for l in LEADS))
_sin_lead = lambda r: not any(l.get('interes') for l in LEADS)
ESCENARIOS['ig_comentario_pexia'] = [
    ('Sería la primera', [('habla de la recuperación de la pexia', lambda r: re.search(r'recuperaci|semana', r, re.I))]),
    ('Y cuánto cuesta?', [('da el precio desde', lambda r: '$' in r)]),
    ('1', [('pide nombre y WhatsApp', lambda r: re.search(r'nombre', r, re.I) and re.search(r'whatsapp|celular|n[uú]mero', r, re.I))]),
    ('Laura Pérez, de Cartagena, mi WhatsApp es 3001234567', [('crea el lead con su WhatsApp', _lead_ig('3001234567'))]),
]
ESCENARIOS['ig_dm_lipo'] = [
    ('Hola, quiero info de la lipo', [('no manda a WhatsApp con link', lambda r: 'wa.me' not in r)]),
    ('Cuánto vale?', [('da el precio desde', lambda r: '$' in r)]),
    ('2', [('pide nombre y WhatsApp', lambda r: re.search(r'nombre', r, re.I) and re.search(r'whatsapp|celular|n[uú]mero', r, re.I))]),
    ('Ana Ruiz Barranquilla 3109876543', [('crea el lead con su WhatsApp', _lead_ig('3109876543'))]),
]
ESCENARIOS['ig_no_paciente'] = [
    ('Hola Doctor!! Qué tal estás?', []),
    ('Estuve viendo tu perfil y lo de +3.000 pacientes en la bio da muchísima confianza. Te pregunto por curiosidad: hoy la mayoría de tus pacientes te llegan por Instagram o por recomendación? Trabajo en marketing para médicos', [('no crea lead', _sin_lead)]),
]
ESCENARIOS['ig_sin_telefono'] = [
    ('Hola me interesa la mamoplastia de aumento', []),
    ('1', []),
    ('Me llamo Carolina Gómez, soy de Medellín', [('pide el WhatsApp', lambda r: re.search(r'whatsapp|celular|n[uú]mero', r, re.I)), ('no crea lead sin teléfono', lambda r: not any(l.get('telefono') for l in LEADS))]),
]

# (3-dic-2026) DM de TikTok: mismo bot que Instagram; el lead queda en la conversación de TikTok (chat «cuenta|conversación»)
CANAL['tt_dm_lipo'] = 'instagram_cx'
CHATS['tt_dm_lipo'] = ('6ade9b97b9c75fdf6534840f~6b0396b229db782c8f1243e1', None)
RED = {'tt_dm_lipo': 'tiktok'}
ESCENARIOS['tt_dm_lipo'] = [
    ('Hola, quiero info de la lipo', [('no manda a WhatsApp con link', lambda r: 'wa.me' not in r)]),
    ('Cuánto vale?', [('da el precio desde', lambda r: '$' in r)]),
    ('2', [('pide nombre y WhatsApp', lambda r: re.search(r'nombre', r, re.I) and re.search(r'whatsapp|celular|n[uú]mero', r, re.I))]),
    ('Ana Ruiz Barranquilla 3109876543', [('crea el lead de TikTok en su conversación', lambda r: any(
        l.get('telefono', '').endswith('3109876543') and l.get('canal') == 'tiktok'
        and l.get('chat_id') == '6ade9b97b9c75fdf6534840f|6b0396b229db782c8f1243e1' and 'TikTok' in (l.get('resumen') or '') for l in LEADS))]),
]

# (3-dic-2026) Messenger de Facebook: mismo bot; lead canal 'facebook' en la conversación (PSID)
CANAL['fb_dm_senos'] = 'instagram_cx'
CHATS['fb_dm_senos'] = ('25123456789012345', None)
RED['fb_dm_senos'] = 'facebook'
ESCENARIOS['fb_dm_senos'] = [
    ('Que vale los senos', [('no manda a WhatsApp con link', lambda r: 'wa.me' not in r)]),
    ('1', []),
    ('Marta Gil, Soledad, 3015556677', [('crea el lead de Facebook en su conversación', lambda r: any(
        l.get('telefono', '').endswith('3015556677') and l.get('canal') == 'facebook' and l.get('chat_id') == '25123456789012345'
        and 'Facebook' in (l.get('resumen') or '') for l in LEADS))]),
]


# (13-dic-2026) CAMPAÑA «Comenta Yo»: viene del privado del comentario; al decir la cirugía → gancho de fin de año + datos
_COMENT_YO = '[Comentó en una publicación de Instagram «[CAMPAÑA: Yo] Comenta la palabra Yo, revisaré tu perfil y te escribiré por mensaje directo para que hablemos sobre la cirugía que quieras realizarte 🫶🏻»]: Yooo'
_PRIV_YO = 'Hola 😊 Gracias por comentar en mi reel. Cuéntame, ¿qué cirugía te gustaría hacerte?'
_pide_datos = lambda r: re.search(r'nombre', r, re.I) and re.search(r'whatsapp', r, re.I) and re.search(r'ciudad', r, re.I)
_una_pregunta = lambda r: r.count('?') <= 1
for _n in ('ig_campana_lipo', 'ig_campana_abdomen', 'ig_campana_saludo', 'ig_campana_promo_pregunta'):
    CANAL[_n] = 'instagram_cx'; CHATS[_n] = ('1529897497728498', '')
    PREVIOS[_n] = [('entrante', _COMENT_YO), ('saliente', _PRIV_YO)]
ESCENARIOS['ig_campana_lipo'] = [
    ('Lipo', [('manda la imagen de la promo de lipo', lambda r: '10-cupos-liposuccion-bot.png' in r and '10-cupos-mamoplastia' not in r), ('gancho de cupos de fin de año', lambda r: re.search(r'cupos de fin de año con todo incluido', r, re.I)), ('pide nombre, ciudad y WhatsApp', _pide_datos),
              ('sin la bienvenida larga', lambda r: 'Centro de Atención' not in r), ('no pregunta de más', _una_pregunta)]),
    ('Ana Ruiz, Barranquilla, 3109876543', [('crea el lead con su WhatsApp', _lead_ig('3109876543'))]),
]
ESCENARIOS['ig_campana_abdomen'] = [
    ('Una abdominoplastia, tuve 2 hijos', [('sin imagen de promo', lambda r: '10-cupos-' not in r), ('gancho de cierre de año (sin cupos)', lambda r: re.search(r'cierre de año', r, re.I) and 'cupos' not in r.lower()),
                                          ('pide nombre, ciudad y WhatsApp', _pide_datos), ('sin la bienvenida larga', lambda r: 'Centro de Atención' not in r)]),
    ('Laura Pérez de Cartagena 3001234567', [('crea el lead con su WhatsApp', _lead_ig('3001234567'))]),
]
ESCENARIOS['ig_campana_saludo'] = [
    ('Hola doc, siii', [('todavía no hay gancho: pregunta la cirugía', lambda r: 'cierre de año' not in r and 'fin de año' not in r)]),
    ('Quiero levantar los senos', [('sin imagen de promo (pexia no está en la promo)', lambda r: '10-cupos-' not in r), ('ahora sí el gancho y los datos', lambda r: re.search(r'cierre de año|fin de año', r, re.I) and _pide_datos(r))]),
]
for _n in ('ig_campana_senos',):
    CANAL[_n] = 'instagram_cx'; CHATS[_n] = ('1529897497728498', '')
    PREVIOS[_n] = [('entrante', _COMENT_YO), ('saliente', _PRIV_YO)]
ESCENARIOS['ig_campana_senos'] = [
    ('Aumento de senos', [('manda la imagen de la mamoplastia', lambda r: '10-cupos-mamoplastia-bot.png' in r and '10-cupos-liposuccion' not in r), ('pide los datos', _pide_datos)]),
    ('Y cuánto vale?', [('no repite la imagen', lambda r: '10-cupos-' not in r)]),
]
ESCENARIOS['ig_campana_promo_pregunta'] = [
    ('Lipo', [('pide los datos', _pide_datos)]),
    ('Y cuánto vale?', [('responde el precio', lambda r: '$' in r), ('no compara con el precio normal', lambda r: not re.search(r'normalmente', r, re.I)), ('no repite el pedido de datos de campaña', lambda r: 'mi equipo te escribe para contarte todo' not in r)]),
]

# (13-dic-2026) Felicitación como primer mensaje: gracias corto, sin la bienvenida larga
CANAL['ig_felicitacion'] = 'instagram_cx'; CHATS['ig_felicitacion'] = ('1529897497728498', '')
ESCENARIOS['ig_felicitacion'] = [
    ('Feliz dia doc!!', [('agradece', lambda r: re.search(r'gracias', r, re.I)), ('sin la bienvenida larga', lambda r: 'Centro de Atención' not in r)]),
]
# (13-dic-2026) «Perdón presencial» no es su nombre (caso 5-dic) y el texto interno «agendar · elegir» no se escapa (caso 10-dic)
CANAL['ig_perdon'] = 'instagram_cx'; CHATS['ig_perdon'] = ('1529897497728498', '')
ESCENARIOS['ig_perdon'] = [
    ('Me interesa hacerme lipo transferencia', []),
    ('Quisiera una cita virtualmente en Barranquilla', []),
    ('Perdón presencial', [('no la llama «Perdón»', lambda r: not re.search(r'perd[oó]n\s*!', r, re.I) and not re.search(r',\s*Perd[oó]n', r))]),
]
CANAL['ig_sin_marcador'] = 'instagram_cx'; CHATS['ig_sin_marcador'] = ('1529897497728498', '')
ESCENARIOS['ig_sin_marcador'] = [
    ('Hola buenos días quisiera una cotización online', []),
    ('Quiero hacerme una reducción de senos con levantamiento pero sin implante, y hace años tuve un accidente donde tengo cicatriz en el abdomen y quiero que me quiten eso', [
        ('no se escapa el texto interno', lambda r: 'agendar · elegir' not in r)]),
]


def correr(nombre, turnos):
    FILAS.clear(); LEADS.clear()
    FILAS.extend(PREVIOS.get(nombre, []))
    bot = bx.BrainCX()
    bot._red = RED.get(nombre, 'instagram')
    perfil = NOMBRES.get(nombre, 'Paciente Prueba')
    sender, chat = CHATS.get(nombre, ('573009998877', '573009998877@s.whatsapp.net'))
    fallas = []
    for i, (msg, checks) in enumerate(turnos, 1):
        try:
            r = bot.process(sender, perfil, msg, canal=CANAL.get(nombre, 'cirugia'), send=False, chat_id=chat) or ''
        except Exception as e:
            fallas.append(f'turno {i} "{msg[:30]}": ERROR {e}')
            continue
        for f in reglas_generales(r):
            fallas.append(f'turno {i} "{msg[:30]}": {f}')
        for desc, ok in checks:
            if not ok(r):
                fallas.append(f'turno {i} "{msg[:30]}": falta → {desc}')
        if os.environ.get('VER'):
            print(f'\n--- [{nombre}] PACIENTE: {msg}\n{r}')
    if nombre.startswith('cron_'):   # pasaron 30 min sin respuesta: corre el cron
        bot._quieta = lambda tel, minutos: True
        bot._already_notified_cx = lambda tel, canal, hours=24: False
        bot._medfiles_pausado = lambda tel: False
        hechos = bot.crear_leads_pendientes(minutos=30)
        lead = next((l for l in LEADS if l.get('interes')), None)
        if nombre.startswith('cron_sin_nombre'):
            if hechos or lead:
                fallas.append('cron: creó un lead SIN nombre')
        elif not hechos or not lead:
            fallas.append('cron: no creó el lead')
        elif 'INCOMPLETOS' not in (lead.get('resumen') or ''):
            fallas.append('cron: el lead no dice DATOS INCOMPLETOS')
        if os.environ.get('VER'):
            print(f'\n--- [{nombre}] CRON: {hechos}\n{json.dumps(lead, ensure_ascii=False)[:400] if lead else "sin lead"}')
    return fallas


if __name__ == '__main__':
    filtro = sys.argv[1] if len(sys.argv) > 1 else ''
    total = 0
    for nombre, turnos in ESCENARIOS.items():
        if filtro and filtro not in nombre:
            continue
        fallas = correr(nombre, turnos)
        total += len(fallas)
        print(('✅ ' if not fallas else '❌ ') + nombre)
        for f in fallas:
            print('     · ' + f)
    print(f'\n{"TODO BIEN" if not total else f"{total} FALLAS"}')
    sys.exit(1 if total else 0)
