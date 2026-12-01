#!/bin/bash
# 生成服务器自动接听「口播」提示音（Asterisk 要 8kHz 单声道 16bit PCM WAV）。
# 用法：改下面的文案 → 跑本脚本 → 把生成的 wav 上传到 VPS /usr/share/asterisk/sounds/ → asterisk -rx "dialplan reload"。
set -e
cd "$(dirname "$0")"

EDGE="$(command -v edge-tts || echo "$HOME/Library/Python/3.9/bin/edge-tts")"   # pip install --user edge-tts
VOICE="zh-CN-YunxiNeural"                                # 默认音色（男声，活泼）。备选见脚本末尾注释。

# 录音开启时播的留言提示
GREETING='Hello! I am SimVoice. 喂，您好哇，我是小蛋蛋。主人这会儿没空接电话，有啥事儿您尽管说，说完按井号键，或者直接挂断也成。我的天哪，别忘了正事儿啊！'
# 录音关闭时（只留一句话就挂）播的提示
NOBODY='Hello! I am SimVoice. 喂，您好哇，我是小蛋蛋。主人这会儿没空接电话，您回头再打吧。得嘞，拜拜！'

mkwav() {  # $1=文本 $2=音色 $3=输出wav
  local tmp; tmp="$(mktemp -t simvoice-tts).mp3"
  "$EDGE" --voice "$2" --text "$1" --write-media "$tmp" >/dev/null
  afconvert -f WAVE -d LEI16@8000 -c 1 "$tmp" "$3"   # 8kHz 单声道 16bit PCM
  rm -f "$tmp"
  python3 -c "import wave;w=wave.open('$3');print('$3:',round(w.getnframes()/w.getframerate(),1),'s',w.getnchannels(),'ch',w.getframerate(),'Hz')"
}

mkwav "$GREETING" "$VOICE" "simvoice-greeting.wav"
mkwav "$NOBODY"   "$VOICE" "simvoice-nobodyavail.wav"

# —— 备选音色（想换就执行下面两行，然后按「音色」改名覆盖到线上的 simvoice-greeting.wav）——
# mkwav "$GREETING" "zh-CN-YunjianNeural" "preview-yunjian.wav"   # 男声，浑厚有劲，像解说/相声
# mkwav "$GREETING" "zh-CN-YunxiaNeural"  "preview-yunxia.wav"    # 男声，卡通可爱，最搞笑
