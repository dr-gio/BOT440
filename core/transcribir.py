"""(6-dic-2026, Dr.: «vamos a colocar lo que el bot interprete el audio»)
Pasa a texto las notas de voz que llegan por WhatsApp, con OpenAI (gpt-4o-mini-transcribe).

Recibe la URL pública del audio ya re-hospedado en Storage (core/media.py) y devuelve el texto,
o None si no hay clave OPENAI_API_KEY, si falla o si el audio viene vacío. Best-effort: ante
cualquier fallo el bot sigue con la respuesta de siempre («¿me lo cuentas por escrito?»).
"""
import json
import os
import urllib.error
import urllib.request
import uuid

MODELO = os.environ.get('OPENAI_TRANSCRIBE_MODEL', 'gpt-4o-mini-transcribe')
_MAX_BYTES = 24 * 1024 * 1024  # límite de OpenAI: 25 MB
_PISTA = ('Conversación de WhatsApp con un consultorio de cirugía plástica en Barranquilla, Colombia. '
          'Palabras frecuentes: lipoescultura, abdominoplastia, mamoplastia, pexia, implantes, explante, '
          'blefaroplastia, rinoplastia, valoración, asesoría, cotización, Dr. Gio.')


def transcribir_audio(url, mime=None, contexto=''):
    clave = os.environ.get('OPENAI_API_KEY', '').strip()
    if not clave or not url:
        if not clave:
            print('[AUDIO] sin OPENAI_API_KEY: no se transcribe', flush=True)
        return None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'BOT440/1.0'}), timeout=20) as r:
            data = r.read(_MAX_BYTES + 1)
            ctype = (mime or r.headers.get('Content-Type') or 'audio/ogg').split(';')[0].strip()
        if not data or len(data) > _MAX_BYTES:
            print(f'[AUDIO] audio vacío o muy grande ({len(data or b"")} bytes)', flush=True)
            return None
        ext = {'audio/ogg': 'ogg', 'audio/mpeg': 'mp3', 'audio/mp4': 'm4a', 'audio/aac': 'm4a',
               'audio/wav': 'wav', 'audio/webm': 'webm', 'audio/amr': 'ogg'}.get(ctype, 'ogg')
        borde = uuid.uuid4().hex
        partes = []
        # (6-dic) Con la última pregunta del bot la transcripción acierta más («tengo la piel floja» salía «El tiempo va»)
        pista = _PISTA + (f' Lo último que le escribió el consultorio: «{contexto.strip()}»' if (contexto or '').strip() else '')
        for k, v in (('model', MODELO), ('language', 'es'), ('prompt', pista), ('response_format', 'json')):
            partes.append(f'--{borde}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        partes.append(f'--{borde}\r\nContent-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
                      f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b'\r\n')
        partes.append(f'--{borde}--\r\n'.encode())
        req = urllib.request.Request('https://api.openai.com/v1/audio/transcriptions', data=b''.join(partes), method='POST',
                                     headers={'Authorization': f'Bearer {clave}',
                                              'Content-Type': f'multipart/form-data; boundary={borde}'})
        with urllib.request.urlopen(req, timeout=45) as r:
            texto = (json.loads(r.read().decode()).get('text') or '').strip()
        print(f'[AUDIO] transcrito ({len(data)} bytes): {texto[:120]!r}', flush=True)
        return texto or None
    except urllib.error.HTTPError as e:
        cuerpo = ''
        try: cuerpo = e.read().decode()[:200]
        except Exception: pass
        print(f'[AUDIO] OpenAI HTTPError {e.code} {cuerpo!r}', flush=True)
    except Exception as e:
        print(f'[AUDIO] error: {e}', flush=True)
    return None
