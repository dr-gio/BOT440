"""Webhook de Zernio para WhatsApp del consultorio (coexistencia).

Zernio manda todos los eventos del equipo a la URL registrada; aquí solo se atienden los mensajes ENTRANTES de WhatsApp
(event=message.received, message.platform=whatsapp). Firma X-Zernio-Signature = HMAC-SHA256 hex del cuerpo con ZERNIO_WEBHOOK_SECRET.
Si llegó por un anuncio de clic a WhatsApp se deja en el log el dato del anuncio (atribución de pauta).
"""
from http.server import BaseHTTPRequestHandler
import json, os, sys, hmac, hashlib, re

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.brain_cx import BrainCX
from core.media import store_whapi_media
from core.zernio_wa import registrar, ZernioWAClient

_TEXTO_MEDIA = {'image': '[IMAGEN]', 'video': '[VIDEO]', 'sticker': '[STICKER]', 'document': '[DOCUMENTO]', 'file': '[DOCUMENTO]', 'audio': '[AUDIO]'}
_MEDIA_TIPO = {'image': 'image', 'video': 'video', 'sticker': 'image', 'document': 'document', 'file': 'document', 'audio': 'audio'}
_VISTOS = set()


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        crudo = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        secreto = os.environ.get('ZERNIO_WEBHOOK_SECRET', '')
        if secreto:
            esperada = hmac.new(secreto.encode(), crudo, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(esperada, (self.headers.get('X-Zernio-Signature') or '').strip()):
                print('[WEBHOOK-ZERNIO] firma no válida', flush=True)
                return self._ok({'error': 'firma'}, 401)
        try:
            e = json.loads(crudo or b'{}')
            eid = e.get('id') or self.headers.get('X-Zernio-Event-Id')
            if eid and eid in _VISTOS:
                return self._ok({'ok': True, 'duplicado': True})
            if eid:
                _VISTOS.add(eid)
            m = e.get('message') or {}
            cuenta = (e.get('account') or {}).get('accountId') or (e.get('account') or {}).get('id')
            # Líneas del consultorio en Zernio (durante el cambio de número son dos): ZERNIO_WA_ACCOUNTS separadas por coma
            propias = [x.strip() for x in (os.environ.get('ZERNIO_WA_ACCOUNTS') or os.environ.get('ZERNIO_WA_ACCOUNT', '')).split(',') if x.strip()]
            if e.get('event') != 'message.received' or m.get('platform') != 'whatsapp' or m.get('direction') == 'outgoing' \
                    or (propias and cuenta and cuenta not in propias):
                return self._ok({'ok': True})
            self._procesar(m, cuenta)
            self._ok({'ok': True})
        except Exception as ex:
            print(f'[WEBHOOK-ZERNIO] Error: {ex}', flush=True)
            self._ok({'error': str(ex)})

    def _procesar(self, m, cuenta=None):
        s = m.get('sender') or {}
        numero = re.sub(r'\D', '', str(s.get('phone') or s.get('id') or ''))
        if not numero:
            return
        registrar(numero, m.get('conversationId'), cuenta)
        text = m.get('text') or ''
        media_url = media_tipo = caption = None
        adj = (m.get('attachments') or [None])[0]
        if adj and adj.get('url'):
            t = adj.get('type', 'file')
            # (6-dic) Zernio pide su clave para bajar el archivo (antes iba vacío → 401 y se perdían fotos y audios)
            _mime = adj.get('mimeType') or {'audio': 'audio/ogg', 'video': 'video/mp4', 'image': 'image/jpeg', 'sticker': 'image/webp'}.get(t)
            media_url = store_whapi_media({'link': adj['url'], 'id': m.get('platformMessageId') or '', 'mime_type': _mime},
                                          os.environ.get('ZERNIO_API_KEY', ''), prefix='wa')
            media_tipo = _MEDIA_TIPO.get(t, 'document')
            caption = text or None
            text = _TEXTO_MEDIA.get(t, '[MEDIA]')
        ref = m.get('referral') or (m.get('metadata') or {}).get('referral') or {}
        if ref:
            print(f"[WEBHOOK-ZERNIO] anuncio {json.dumps(ref)[:300]}", flush=True)
        name = s.get('name') or ''
        print(f"[WEBHOOK-ZERNIO] sender={numero} name={name!r} text={text[:60]!r} media={'yes' if media_url else 'no'}", flush=True)
        # (6-dic) Zernio manda «[Unsupported message]» (sin adjunto) junto con algunos audios: no es algo que la persona escribió
        if not media_url and text.strip().lower() == '[unsupported message]':
            print(f"[WEBHOOK-ZERNIO] {numero}: [Unsupported message] — no se contesta", flush=True)
            return
        if text:
            b = BrainCX()
            b.whapi = ZernioWAClient()  # lo que entra por Zernio se contesta por Zernio, aunque WHAPI siga activo en el 318
            b.process(numero, name, text, 'cirugia', chat_id=f'{numero}@s.whatsapp.net',
                              media_url=media_url, media_tipo=media_tipo if media_url else None,
                              media_caption=caption if media_url else None)

    def _ok(self, data, code=200):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *a): pass
