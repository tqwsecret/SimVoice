#!/usr/bin/python3
"""One bounded server-local job per invocation. Run under systemd resource limits."""
import audioop, fcntl, json, os, re, signal, subprocess, tempfile, time, wave
from pathlib import Path
import voice_storage as storage
import transcription as jobs
import tg_notify
ROOT=os.environ.get('SIMVOICE_VOICE_ROOT','/var/lib/simvoice-voice')
# 转写引擎：SenseVoice-Small（sherpa-onnx int8），中文短句准确、单核也快；Whisper 已下线。
SHERPA_CLI = '/opt/simvoice-asr/bin/sherpa-onnx-offline'
SHERPA_MODEL = '/opt/simvoice-asr/model/model.int8.onnx'
SHERPA_TOKENS = '/opt/simvoice-asr/model/tokens.txt'
HALLUCINATION = ('字幕制作', '字幕製作', '请不吝点赞', '請不吝點數', '订阅', '訂閱',
                 '谢谢观看', '謝謝觀看', 'amara.org', '中文字幕', '明镜与点点')
# 这台手机可能出现的语言：中文（含粤语）与英文。检测成别的语言基本就是幻觉。
ALLOWED_LANGUAGES = ('zh', 'yue', 'en')
class Busy(Exception):pass

def _repeated_only(tokens):
    """整段是不是同一个小片段在循环（「不可不可 不可不可 …」）。"""
    count = len(tokens)
    if count < 4: return False
    for size in range(1, count // 2 + 1):
        if count % size: continue
        unit = tokens[:size]
        if all(tokens[index] == unit[index % size] for index in range(count)): return True
    return False

def _repeated_cjk(text):
    """中文没有空格，按字符找「同一小段连续重复且占了半篇以上」（如「你你好你你好…」）。"""
    compact = re.sub(r'[\s，。？！、,.?!]', '', text)
    total = len(compact)
    if total < 8: return False
    for size in range(1, 6):
        index = 0
        while index + size * 4 <= total:
            unit = compact[index:index + size]
            cursor = index
            copies = 0
            while cursor + size <= total and compact[cursor:cursor + size] == unit:
                cursor += size; copies += 1
            if copies >= 4 and copies * size >= total * 0.5: return True
            index = cursor if copies else index + 1
    return False

def _trim_repetition(text):
    """把结尾那段「同一小节连着复读≥4 次」的幻觉尾巴砍掉，保留前面真的听清的部分。"""
    total = len(text)
    cut = total
    for size in range(1, 5):
        index = 0
        while index + size * 4 <= total:
            unit = text[index:index + size]
            if not unit.strip():
                index += 1; continue
            cursor = index + size; copies = 1
            while cursor + size <= total and text[cursor:cursor + size] == unit:
                cursor += size; copies += 1
            if copies >= 4 and cursor >= total - 2:
                cut = min(cut, index)
                index = cursor
            else:
                index += 1
    if cut >= total:
        return text
    return text[:cut].rstrip('，。？！、,.?! ')

def _dominant_chars(text, limit=0.45):
    """两个字符占了四成半以上（「不卡不卡卡卡…」这种噪声复读）→ 整段判为幻觉。

    短句不判（英文 10 个字母里 e/h 出现几次是正常的），只对长文本生效。
    """
    compact = re.sub(r'[\s，。？！、,.?!]', '', text)
    if len(compact) < 12: return False
    counts = {}
    for char in compact:
        counts[char] = counts.get(char, 0) + 1
    top = sorted(counts.values(), reverse=True)[:2]
    return sum(top) >= len(compact) * limit

def _script(text):
    """这段文字主要用什么文字：汉字 / 假名 / 拉丁字母。"""
    han = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
    kana = sum(1 for ch in text if '\u3040' <= ch <= '\u30ff')
    latin = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    if kana > latin and kana > han: return 'kana'
    if han >= latin and han: return 'han'
    return 'latin'

def sanitize(text, language=None):
    """去掉重复/字幕/跨语言类幻觉；返回空串时 App 显示「未识别到文字」。"""
    cleaned = ' '.join((text or '').split())
    if not cleaned: return ''
    if _repeated_only(cleaned.split(' ')) or _repeated_cjk(cleaned) or _dominant_chars(cleaned): return ''
    cleaned = _trim_repetition(cleaned)
    if len(cleaned) < 2: return ''
    lowered = cleaned.lower()
    if len(cleaned) <= 60 and any(item.lower() in lowered for item in HALLUCINATION): return ''
    if language:
        if language not in ALLOWED_LANGUAGES: return ''
        expected = 'han' if language in ('zh', 'yue') else ('kana' if language == 'ja' else 'latin')
        if _script(cleaned) != expected: return ''
    return cleaned

def idle():
    try:
        result=subprocess.run(['/usr/sbin/asterisk','-rx','core show channels count'],capture_output=True,text=True,timeout=3)
        return result.returncode==0 and re.search(r'^0 active channels$',result.stdout,re.M) is not None
    except (OSError,subprocess.TimeoutExpired):return False

def run_sensevoice(wav, language='auto'):
    """SenseVoice-Small（sherpa-onnx 静态二进制）转写一段 16k 单声道 wav。"""
    tag = language if language in ('zh', 'en') else 'auto'
    args = [SHERPA_CLI,
            '--tokens=' + SHERPA_TOKENS,
            '--sense-voice-model=' + SHERPA_MODEL,
            '--sense-voice-language=' + tag,
            '--sense-voice-use-itn=1',
            '--num-threads=1',
            str(wav)]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    started = time.monotonic()
    payload = ''
    try:
        while process.poll() is None:
            time.sleep(0.2)
            # 有真实通话就让路，之后从原始录音重来
            if not idle(): raise Busy()
            if time.monotonic() - started > 300: raise TimeoutError()
        if process.returncode: raise RuntimeError('engine_failed')
        payload = process.stdout.read()
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.wait(timeout=3)
            except subprocess.TimeoutExpired: process.kill(); process.wait()
    line = [item for item in payload.strip().splitlines() if item.strip().startswith('{')]
    if not line: return ''
    data = json.loads(line[-1])
    detected = (data.get('lang') or '').strip('<|>') or None      # "<|zh|>" → "zh"
    if detected == 'nospeech': return ''
    return sanitize(data.get('text', ''), detected)

def call_settings(root, ident):
    """ 按「这段录音所属的网关」取有效设置（全局设置 + 该设备的覆盖）。
    单设备（设备 1 没有覆盖）时与 storage.settings(root) 完全一致 —— 老行为不变。
    """
    return storage.settings_for(root, storage.recording_device(root, ident))

# 单段内存随时长增长：120 秒一段时，超过约 70 秒的录音会超过 MemoryMax=448M 被杀。
CHUNK_SECONDS=45
MAX_CHUNKS=800

def transcribe(root,ident):
    parts=[]
    with storage.open_audio(root,ident) as source, wave.open(source,'rb') as wav, tempfile.TemporaryDirectory(prefix='simvoice-asr-') as temp:
        channels,width,rate=wav.getnchannels(),wav.getsampwidth(),wav.getframerate()
        if width!=2 or channels not in (1,2):raise ValueError('unsupported_audio')
        # worker 只认 App 回填的 transcribe_language_used；
        # 空串 = 自动识别
        language=call_settings(root,ident).get('transcribe_language_used') or 'auto'
        for index in range(MAX_CHUNKS):
            if not idle():raise Busy()
            if not call_settings(root,ident)['transcribe']:raise Busy()
            with storage.connection(root) as db:
                if not db.execute("SELECT 1 FROM recordings WHERE id=? AND status='ready'",(ident,)).fetchone():raise FileNotFoundError()
            raw=wav.readframes(rate*CHUNK_SECONDS)
            if not raw:break
            if channels==2:raw=audioop.tomono(raw,2,0.5,0.5)
            if rate!=16000:raw,_=audioop.ratecv(raw,2,1,rate,16000,None)
            file=Path(temp)/'chunk.wav'
            with wave.open(str(file),'wb') as chunk:
                chunk.setnchannels(1);chunk.setsampwidth(2);chunk.setframerate(16000);chunk.writeframes(raw)
            parts.append(run_sensevoice(file,language))
        else:raise ValueError('recording_too_long')
    return '\n'.join(part for part in parts if part)

def main():
    os.umask(0o007)
    with open(Path(ROOT)/'transcribe.lock','a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        jobs.recover(ROOT)
        # 不再用「管理员的全局开关」当整站开关，
        # 也不让关闭转写的账号堵住队首：逐台设备按它所属账号的策略筛选。
        if not idle():return
        jobs.enqueue(ROOT)
        ident=jobs.claim(ROOT,allowed=lambda device: bool(storage.settings_for(ROOT, device).get('transcribe')))
        if not ident:return
        try:jobs.complete(ROOT,ident,transcribe(ROOT,ident))
        except Busy:jobs.defer(ROOT,ident)
        except FileNotFoundError:jobs.fail(ROOT,ident,'recording_missing')
        except Exception:jobs.fail(ROOT,ident,'transcription_failed')
        else:tg_notify.notify(ROOT,ident) # Outbox only; this process has no network.

if __name__=='__main__':main()
