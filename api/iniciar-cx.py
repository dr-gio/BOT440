"""Inicia conversaciones de WhatsApp desde el bot de cirugías.

GET /iniciar-cx → envía los mensajes que estén en la cola public.bot_envios (estado 'pendiente').
Solo se envía lo que ya está en la cola (la base no deja escribirla desde afuera), y cada mensaje queda
en el historial del bot (conversaciones_440) para que, cuando la persona responda, el bot siga la conversación.
"""
from http.server import BaseHTTPRequestHandler
import json, os, sys, re, urllib.request

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.brain_cx import BrainCX


def _rpc(nombre, cuerpo):
    url = os.environ.get('SUPABASE_URL', '').rstrip('/') + f'/rest/v1/rpc/{nombre}'
    key = os.environ.get('SUPABASE_ANON_KEY', '')
    req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(), method='POST', headers={
        'apikey': key, 'Authorization': f'Bearer {key}', 'Content-Type': 'application/json', 'User-Agent': 'BOT440/1.0'})
    with urllib.request.urlopen(req, timeout=15) as r:
        txt = r.read()
        return json.loads(txt) if txt else None


def _enviar(brain, e, tel):
    """WHAPI: texto libre. Zernio (API oficial): texto libre solo si la persona escribió hace menos de 24 h;
    si no, plantilla aprobada (ZERNIO_PLANTILLA_INICIO, variable 1 = primer nombre)."""
    if not hasattr(brain.whapi, 'send_template'):
        return brain.whapi.send_text(tel, e['texto'])
    from datetime import datetime, timezone, timedelta
    from core.zernio_wa import registrar
    conv = (_rpc('bot_envio_conversacion', {'p_envio': e['id']}) or [None])[0]
    if conv:
        registrar(tel, conv.get('conversacion'), conv.get('cuenta'))
        ult = conv.get('ultimo_entrante')
        if ult and datetime.fromisoformat(ult.replace('Z', '+00:00')) > datetime.now(timezone.utc) - timedelta(hours=23, minutes=30):
            return brain.whapi.send_text(tel, e['texto'])
        if ult:
            # Ya había escrito, pero hace más de 24 h: decisión del Dr. (2-dic) → sin plantilla, la retoma su asesora desde el 318
            return {'error': 'fuera de 24 h: lo retoma la coordinadora desde el celular (sin plantilla)'}
    # Nunca le ha escrito al WhatsApp (dejó su número en redes): primer mensaje con la plantilla aprobada
    plantilla = os.environ.get('ZERNIO_PLANTILLA_INICIO', '').strip()
    if not plantilla:
        return {'error': 'fuera de 24 h: falta plantilla aprobada (ZERNIO_PLANTILLA_INICIO)'}
    # Variables que dejó MedFiles al encolar (nombre, red, procedimiento, asesora); si no hay, solo el nombre
    variables = e.get('plantilla_vars') or [((e.get('nombre') or '').split() or ['😊'])[0].title()]
    return brain.whapi.send_template(tel, plantilla, os.environ.get('ZERNIO_PLANTILLA_IDIOMA', 'es'), [str(v) for v in variables])


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        resultado = []
        try:
            pendientes = _rpc('bot_envios_tomar', {}) or []
            brain = BrainCX()
            for e in pendientes:
                tel = re.sub(r'\D', '', e.get('telefono') or '')
                try:
                    r = _enviar(brain, e, tel)
                    ok = bool(isinstance(r, dict) and r.get('sent'))
                    if ok:
                        # marca_bot: nota interna (ej. <<<NOTIFY>>> de un lead de redes) para que el bot sepa que ya dejó sus datos
                        guardado = e['texto'] + (('\n\n' + e['marca_bot']) if e.get('marca_bot') else '')
                        brain._save_message(tel, e.get('nombre') or None, guardado, 'saliente', 'bot', canal='cirugia')
                    _rpc('bot_envio_marcar', {'p_id': e['id'], 'p_ok': ok, 'p_error': None if ok else str(r)[:300]})
                    resultado.append({'telefono': tel, 'ok': ok})
                    print(f"[INICIAR-CX] {tel} ok={ok}", flush=True)
                except Exception as ex:
                    _rpc('bot_envio_marcar', {'p_id': e['id'], 'p_ok': False, 'p_error': str(ex)[:300]})
                    resultado.append({'telefono': tel, 'ok': False})
            self._json(200, {'enviados': resultado})
        except Exception as ex:
            print(f"[INICIAR-CX] error: {ex}", flush=True)
            self._json(500, {'error': str(ex)[:200]})

    def _json(self, code, data):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *a): pass
