"""(6-dic-2026, Dr.: «ármalo en modo espejo para probarlo»)
Respuesta en nota de voz SOLO cuando la persona mandó un audio (modo espejo).

1. guion_hablado(): Claude Haiku resume la respuesta escrita en 2-3 frases para decir en voz alta
   (sin links, sin precios, sin números de menú; el texto completo se manda igual por escrito).
2. sintetizar(): OpenAI gpt-4o-mini-tts → audio ogg/opus (el formato de las notas de voz de WhatsApp).
3. subir(): lo guarda en Storage (conversaciones-media/voz/…) y devuelve la URL pública para Zernio.

Control con variables de Vercel (sin ellas queda en prueba solo para el Dr.):
  VOZ_ESPEJO = off | prueba | on        (por defecto: prueba)
  VOZ_TELEFONOS = 57300...,57...        (números que la reciben en modo prueba; por defecto el del Dr.)
  VOZ_OPENAI = marin                    (voz de OpenAI; se prueban en openai.fm)
Best-effort: si algo falla devuelve None y el bot sigue solo con el texto.
"""
import json
import os
import re
import urllib.error
import urllib.request
import uuid

_TEL_DR = '573003863910'
_INSTRUCCIONES = ('Idioma: español con acento mexicano neutro y natural (de Ciudad de México, suave, sin exagerar ni caricaturizar). '
                  'Usa «tú», nunca voseo.\n'
                  'Voz: dramática con tono AGUDO: más aguda de lo normal, brillante y ligera, juvenil; nada grave, ni ronca ni profunda; '
                  'íntima, como quien cuenta algo especial cerquita al oído, con presencia y mucha expresión.\n'
                  'Tono: cálido, seguro y envolvente, de coordinadora de un consultorio de cirugía plástica; dramático sin sonar a misterio ni a miedo.\n'
                  'Ritmo: MUY RÁPIDO y fluido, bastante más rápido que una conversación normal, como una nota de voz de WhatsApp '
                  'de alguien con energía; sin alargar las vocales y casi sin pausas, solo micro-pausas para dar énfasis.\n'
                  'Énfasis: resalta con intención lo importante (el nombre de la persona, «tu valoración», «el doctor Gio»). '
                  'Pronuncia «Gio» como «Yío».')


def habilitada(telefono):
    modo = os.environ.get('VOZ_ESPEJO', 'prueba').strip().lower()
    if modo == 'on':
        return True
    if modo != 'prueba':
        return False
    tels = [re.sub(r'\D', '', t) for t in os.environ.get('VOZ_TELEFONOS', _TEL_DR).split(',') if t.strip()]
    return re.sub(r'\D', '', str(telefono or '')) in tels


def guion_hablado(texto, anthropic_key, pregunta=''):
    """Versión corta para decir en voz alta. None si no hay nada que decir."""
    limpio = re.sub(r'<<<[A-Z_]+>>>.*?<<<END[A-Z_]*>>>', '', texto or '', flags=re.S)
    limpio = re.sub(r'<<<PARTE>>>', '\n\n', limpio).strip()
    if not limpio or not anthropic_key:
        return None
    payload = json.dumps({
        'model': 'claude-haiku-4-5-20251001', 'max_tokens': 300,
        'system': ('Convierte este mensaje de WhatsApp de un consultorio de cirugía plástica en lo que una coordinadora '
                   'diría en una nota de voz corta, en el MISMO idioma del mensaje. Reglas: lo PRIMERO es contestar directo '
                   'lo que la persona preguntó, con los nombres propios que el mensaje dé (empresas, planes, procedimientos, '
                   'ej. «Finanmed»): nunca los omitas; máximo 3 frases y 60 palabras; '
                   'español de Colombia tuteando (tú, puedes, vuelves, te haces): NUNCA voseo (vos, podés, volvés, te hacés); '
                   'tono cálido y natural, tuteando; sin emojis, sin asteriscos, sin links, sin números de teléfono; '
                   'NUNCA digas precios ni cifras de dinero; no leas listas ni opciones numeradas: resume la idea. '
                   'Si el mensaje trae links, precios, opciones para elegir o datos para copiar, termina con una frase como '
                   '«Te dejo los detalles por escrito aquí abajo». No inventes nada que no esté en el mensaje. '
                   'Escribe «doctor Gio» en lugar de «Dr. Gio». Devuelve SOLO el texto a decir.'),
        'messages': [{'role': 'user', 'content': (f'Lo que preguntó la persona: {pregunta}\n\n' if pregunta else '') + f'Mensaje escrito del consultorio:\n{limpio}'}],
    }).encode()
    req = urllib.request.Request('https://api.anthropic.com/v1/messages', data=payload, method='POST', headers={
        'x-api-key': anthropic_key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read())
    guion = ''.join(b.get('text', '') for b in data.get('content', []) if b.get('type') == 'text').strip()
    return guion or None


def sintetizar(guion, voz=None):
    clave = os.environ.get('OPENAI_API_KEY', '').strip()
    if not clave or not guion:
        return None
    payload = json.dumps({'model': os.environ.get('VOZ_MODELO', 'gpt-4o-mini-tts'), 'voice': voz or os.environ.get('VOZ_OPENAI', 'marin'),
                          'input': guion, 'instructions': _INSTRUCCIONES, 'response_format': 'opus'}).encode()
    req = urllib.request.Request('https://api.openai.com/v1/audio/speech', data=payload, method='POST', headers={
        'Authorization': f'Bearer {clave}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read() or None


def subir(datos):
    sb_url = os.environ.get('SUPABASE_URL', '').rstrip('/')
    sb_key = os.environ.get('SUPABASE_SERVICE_KEY') or os.environ.get('SUPABASE_ANON_KEY', '')
    if not sb_url or not sb_key or not datos:
        return None
    ruta = f'voz/{uuid.uuid4().hex}.ogg'
    req = urllib.request.Request(f'{sb_url}/storage/v1/object/conversaciones-media/{ruta}', data=datos, method='POST', headers={
        'Authorization': f'Bearer {sb_key}', 'apikey': sb_key, 'Content-Type': 'audio/ogg',
        'User-Agent': 'BOT440/1.0 (servidor)'})
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status not in (200, 201):
            return None
    return f'{sb_url}/storage/v1/object/public/conversaciones-media/{ruta}'


def nota_de_voz(texto, anthropic_key, pregunta=''):
    """Texto de la respuesta → URL pública de la nota de voz (o None). Devuelve (url, guion)."""
    try:
        guion = guion_hablado(texto, anthropic_key, pregunta)
        audio = sintetizar(guion)
        url = subir(audio)
        print(f'[VOZ] guion={guion!r} bytes={len(audio or b"")} url={url}', flush=True)
        return url, guion
    except urllib.error.HTTPError as e:
        cuerpo = ''
        try: cuerpo = e.read().decode()[:200]
        except Exception: pass
        print(f'[VOZ] HTTPError {e.code} {cuerpo!r}', flush=True)
    except Exception as e:
        print(f'[VOZ] error: {e}', flush=True)
    return None, None


def voces_comparar(telefono):
    """(6-dic) Solo en modo prueba: voces a comparar, cada una en su nota de voz (VOZ_COMPARAR=marin,shimmer). [] = una sola."""
    if os.environ.get('VOZ_ESPEJO', 'prueba').strip().lower() != 'prueba' or not habilitada(telefono):
        return []
    return [v.strip() for v in os.environ.get('VOZ_COMPARAR', 'marin,shimmer').split(',') if v.strip()]


def notas_comparar(texto, anthropic_key, pregunta, voces):
    """Mismo guion en varias voces → [(voz, url)]."""
    salida = []
    try:
        guion = guion_hablado(texto, anthropic_key, pregunta)
        print(f'[VOZ] comparar {voces} guion={guion!r}', flush=True)
        for v in voces:
            try:
                url = subir(sintetizar(guion, v))
                if url:
                    salida.append((v, url))
            except Exception as e:
                print(f'[VOZ] {v} error: {e}', flush=True)
    except Exception as e:
        print(f'[VOZ] comparar error: {e}', flush=True)
    return salida
