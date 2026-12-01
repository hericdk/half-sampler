#!/usr/bin/env python3
"""½ sampler: the instruments' separation for the published site (sampler.half.social/api/stems), behind nginx.
Only this: a sound sent from the page is split by Demucs (htdemucs) into drums, bass, vocals and the rest.
No YouTube, no files of the machine, nothing kept: each job's folder goes away after a while.
POST /api/stems/wav  (audio/wav body, up to 2 min 30 s)  -> {job}
GET  /api/stems                                         -> {ready, models}
GET  /api/stems/<job>                                   -> {state, pct, stems: {drums: url, ...}}
GET  /api/stems/f/<job>/<name>.mp3                      -> the part, as MP3
Run: STEMS_PY=/opt/half-stems/bin/python python3 stems-server.py [port]  (systemd, as its own user, on 127.0.0.1)"""
import json, os, re, shutil, subprocess, sys, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 5310
STEMS_PY = os.environ.get('STEMS_PY', '/opt/half-stems/bin/python')
WORK = Path(os.environ.get('STEMS_WORK') or Path(tempfile.gettempdir()) / 'half-stems')
MODEL, NAMES = 'htdemucs', ('drums', 'bass', 'vocals', 'other')
MAX_BYTES, MAX_SECS, KEEP_SECS, MAX_WAITING = 60 * 1024 * 1024, 150, 30 * 60, 4
JOBS, QUEUE, LOCK, WAKE = {}, [], threading.Lock(), threading.Event()
WORK.mkdir(parents=True, exist_ok=True)


def duration(f):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(f)], capture_output=True, text=True, timeout=30)
    return float(out.stdout.strip() or 0)


def run(job):
    J, d = JOBS[job], WORK / job
    try:
        clean = d / 'mix.wav'   # (whatever came in, read again as a plain stereo WAV: nothing else reaches Demucs)
        r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(d / 'in.wav'), '-t', str(MAX_SECS), '-ac', '2', '-ar', '44100', '-c:a', 'pcm_s16le', str(clean)], capture_output=True, timeout=120)
        (d / 'in.wav').unlink(missing_ok=True)
        if r.returncode or not clean.exists():
            raise RuntimeError('não deu para ler o áudio')
        J.update(state='separando', pct=5)
        env = dict(os.environ, OMP_NUM_THREADS='2', MKL_NUM_THREADS='2')
        p = subprocess.Popen([STEMS_PY, '-m', 'demucs', '-n', MODEL, '-d', 'cpu', '-j', '1', '--mp3', '--mp3-bitrate', '256', '-o', str(d), str(clean)],
                             stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, bufsize=1, env=env)
        buf = ''
        while True:
            ch = p.stderr.read(1)
            if not ch:
                break
            buf = (buf + ch)[-200:]
            m = re.findall(r'(\d+)%\|', buf)
            if m:
                J['pct'] = max(J['pct'], 5 + int(m[-1]) * 0.93)
        if p.wait() != 0:
            raise RuntimeError('a separação falhou')
        clean.unlink(missing_ok=True)
        out = d / MODEL / 'mix'
        J['stems'] = {k: f'/api/stems/f/{job}/{k}.mp3' for k in NAMES if (out / f'{k}.mp3').exists()}
        J.update(state='pronto', pct=100)
    except Exception as e:
        J.update(state='erro', error=str(e))


def worker():   # one at a time: the machine has 2 processors
    while True:
        WAKE.wait(); WAKE.clear()
        while True:
            with LOCK:
                job = QUEUE.pop(0) if QUEUE else None
            if not job:
                break
            run(job)


def sweeper():   # nothing kept: each job's folder and record go away after KEEP_SECS
    while True:
        time.sleep(60)
        now = time.time()
        with LOCK:
            old = [j for j, J in JOBS.items() if now - J['t0'] > KEEP_SECS and J['state'] in ('pronto', 'erro')]
            for j in old:
                JOBS.pop(j, None)
        for j in old:
            shutil.rmtree(WORK / j, ignore_errors=True)
        for d in WORK.iterdir():   # (and whatever a restart left behind)
            if d.is_dir() and d.name not in JOBS and now - d.stat().st_mtime > KEEP_SECS:
                shutil.rmtree(d, ignore_errors=True)


class H(BaseHTTPRequestHandler):
    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header('Content-Type', 'application/json; charset=utf-8'); self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/stems':
            return self.send_json({'ready': Path(STEMS_PY).exists(), 'models': [MODEL], 'max': MAX_SECS})
        m = re.match(r'^/api/stems/([0-9a-f]{32})$', path)
        if m:
            J = JOBS.get(m.group(1))
            if not J:
                return self.send_json({'state': 'erro', 'error': 'separação não encontrada'}, 404)
            pos = QUEUE.index(m.group(1)) + 1 if m.group(1) in QUEUE else 0
            return self.send_json({k: v for k, v in J.items() if k not in ('t0', 'ip')} | ({'fila': pos} if pos else {}))
        m = re.match(r'^/api/stems/f/([0-9a-f]{32})/(drums|bass|vocals|other)\.mp3$', path)
        if m and m.group(1) in JOBS:
            f = WORK / m.group(1) / MODEL / 'mix' / f'{m.group(2)}.mp3'
            if f.is_file():
                b = f.read_bytes()
                self.send_response(200); self.send_header('Content-Type', 'audio/mpeg'); self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b); return
        self.send_json({'error': 'não encontrado'}, 404)

    def do_POST(self):
        if self.path.split('?')[0] != '/api/stems/wav':
            return self.send_json({'error': 'não encontrado'}, 404)
        n, ip = int(self.headers.get('Content-Length') or 0), self.headers.get('X-Real-IP', '')
        if not 44 < n <= MAX_BYTES:
            return self.send_json({'error': 'áudio grande demais: até 2 min'}, 413)
        with LOCK:
            if any(J['ip'] == ip and J['state'] in ('na fila', 'separando') for J in JOBS.values()):
                return self.send_json({'error': 'você já tem uma separação em andamento: espere terminar'}, 429)
            if len(QUEUE) >= MAX_WAITING:
                return self.send_json({'error': 'muita gente separando agora: tente de novo em alguns minutos'}, 429)
        job = uuid.uuid4().hex; d = WORK / job; d.mkdir()
        (d / 'in.wav').write_bytes(self.rfile.read(n))
        try:
            secs = duration(d / 'in.wav')
        except Exception:
            secs = 0
        if not 0 < secs <= MAX_SECS + 0.5:
            shutil.rmtree(d, ignore_errors=True)
            return self.send_json({'error': 'escolha um trecho de até 2 min 30 s' if secs else 'não deu para ler o áudio'}, 400)
        with LOCK:
            JOBS[job] = {'state': 'na fila', 'pct': 0, 't0': time.time(), 'ip': ip}; QUEUE.append(job)
        WAKE.set()
        self.send_json({'job': job})

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=sweeper, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', PORT), H).serve_forever()
