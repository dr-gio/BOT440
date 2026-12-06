"""WhatsApp por Zernio (coexistencia: número del consultorio en la app WhatsApp Business + API).

Mismo uso que WhapiClient (send_text, send_image, numero_de_lid) para que BrainCX no cambie.
Se activa con WHATSAPP_PROVEEDOR=zernio. Variables: ZERNIO_API_KEY, ZERNIO_WA_ACCOUNT (accountId del número en Zernio).
Zernio trabaja por conversación: el webhook de entrada registra número → conversationId (registrar()) antes de llamar a BrainCX.
Fuera de las 24 h solo se puede escribir con plantilla (send_template, crea o reusa la conversación).
"""
import os, json, re, urllib.request, urllib.error

BASE = 'https://zernio.com/api/v1'
_CONV = {}  # número → (conversationId, accountId) (vive mientras dure la función)


def registrar(numero, conversation_id, account_id=None):
    # account_id = la línea por la que escribió (durante el cambio de número hay dos líneas en Zernio)
    n = re.sub(r'\D', '', str(numero or '').split('@')[0])
    if n and conversation_id:
        _CONV[n] = (conversation_id, account_id)


class ZernioWAClient:
    def __init__(self, api_key=None, account_id=None):
        self.key = api_key or os.environ.get('ZERNIO_API_KEY', '')
        self.account = account_id or os.environ.get('ZERNIO_WA_ACCOUNT', '')
        print(f"[ZERNIO-WA INIT] account={self.account!r} key_len={len(self.key)}", flush=True)

    @staticmethod
    def _num(to):
        return re.sub(r'\D', '', str(to or '').split('@')[0])

    def _conv(self, to):
        c = _CONV.get(self._num(to))
        if not c:
            return None
        if c[1]:
            self.account = c[1]  # se contesta por la misma línea por la que escribió
        return c[0]

    def send_text(self, to, text):
        conv = self._conv(to)
        if not conv:
            print(f"[ZERNIO-WA] sin conversación para {self._num(to)} (fuera de 24 h → usar plantilla)", flush=True)
            return {'error': 'sin_conversacion'}
        return self._post(f'/inbox/conversations/{conv}/messages', {'accountId': self.account, 'message': text})

    def send_image(self, to, url, caption=''):
        conv = self._conv(to)
        if not conv:
            return {'error': 'sin_conversacion'}
        # 4-dic: Zernio pide attachmentUrl + attachmentType (con «attachments» la imagen no salía)
        body = {'accountId': self.account, 'attachmentUrl': url, 'attachmentType': 'image'}
        if caption:
            body['message'] = caption
        return self._post(f'/inbox/conversations/{conv}/messages', body)

    def send_audio(self, to, url):
        # (6-dic) Nota de voz (ogg/opus) — respuesta en modo espejo cuando la persona mandó audio (core/voz.py)
        conv = self._conv(to)
        if not conv:
            return {'error': 'sin_conversacion'}
        return self._post(f'/inbox/conversations/{conv}/messages', {'accountId': self.account, 'attachmentUrl': url, 'attachmentType': 'audio'})

    def send_template(self, to, nombre, idioma='es', variables=None):
        r = self._post('/inbox/conversations', {'accountId': self.account, 'participantId': self._num(to),
                                                'templateName': nombre, 'templateLanguage': idioma,
                                                'templateParams': [str(v) for v in (variables or [])]})
        conv = ((r.get('data') or {}).get('conversationId') or (r.get('data') or {}).get('id')) if isinstance(r, dict) else None
        if conv:
            registrar(to, conv, self.account)
        return r

    def numero_de_lid(self, lid):
        # La API oficial entrega el número real: no hay LID
        return ''

    def _post(self, ruta, payload):
        print(f"[ZERNIO-WA] POST {ruta}", flush=True)
        try:
            req = urllib.request.Request(BASE + ruta, json.dumps(payload).encode(), {
                'Authorization': f'Bearer {self.key}', 'Content-Type': 'application/json',
                'User-Agent': 'BOT440/1.0 (servidor)'}, method='POST')
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = json.loads(r.read() or b'{}')
                d = resp.get('data') or {}
                mid = d.get('messageId') or d.get('id') or ''
                print(f"[ZERNIO-WA] OK id={mid}", flush=True)
                return {'sent': True, 'message': {'id': mid}, **resp}
        except urllib.error.HTTPError as e:
            body = ''
            try: body = e.read().decode()[:400]
            except Exception: pass
            print(f"[ZERNIO-WA] HTTPError {e.code} body={body!r}", flush=True)
            return {'error': f'HTTP {e.code}', 'body': body}
        except Exception as e:
            print(f'[ZERNIO-WA] Error: {e}', flush=True)
            return {'error': str(e)}
