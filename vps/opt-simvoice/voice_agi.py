#!/usr/bin/python3
"""Asterisk AGI: no shell expansion, caller-controlled paths or network calls."""
import os, sys, re, signal
import voice_storage as storage
ROOT='/var/lib/simvoice-voice'
os.umask(0o007)
signal.signal(signal.SIGHUP, signal.SIG_IGN)

def command(value):
    print(value,flush=True)
    return sys.stdin.readline().strip()

def variable(name,value):
    value=str(value).replace('\\','\\\\').replace('"','\\"').replace('\n',' ').replace('\r',' ')
    command(f'SET VARIABLE {name} "{value}"')

def get(name):
    response=command('GET VARIABLE '+name)
    match=re.match(r'200 result=1 \((.*)\)',response)
    return match.group(1) if match else ''

def policy():
    """服务端写出的账号策略表（policy.json）：设备→账号、端点→账号、管理员账号号。

    【F1】读不到时返回 {}，调用方一律退回「老行为」（不因策略文件缺失把电话拦死）。
    """
    return storage.policy(ROOT)

def endpoint_of(channel):
    """PJSIP/1201-0000000 → '1201'（App 端点的号码）。"""
    match=re.match(r'PJSIP/(\d+)', channel or '')
    return match.group(1) if match else ''

def endpoint_devices(data, endpoint):
    """策略里映射到这个端点的设备号列表（正常只有一个；多个 = 数据冲突）。"""
    found=[]
    for device, mapped in ((data or {}).get('device_endpoints') or {}).items():
        if mapped==endpoint:
            try: found.append(int(device))
            except (ValueError, TypeError): pass
    return found

def device_from_channel(channel, data=None):
    """ 从 agi_channel（如 PJSIP/1001-0000000c）认出是哪台蜂窝网关。

    【2026-11-29】先按服务端 policy 的 device_endpoints 反查（权威）：设备号和端点早就没有固定公式了
    （例如设备 9002 用的是 1102，老公式会认成设备 3）。只有策略里查不到时才用老槽位规则
    （设备 1 = 1001；设备 2~8 = 1101~1107）。同一个端点映射到多台设备（数据冲突）时不猜：返回 None，
    调用方按「归属无法验证」处理（不振铃任何人的 App）。完全认不出来仍当设备 1（老行为）。
    """
    match=re.match(r'PJSIP/(\d+)', channel or '')
    if not match: return 1
    endpoint=match.group(1)
    if data is None: data=policy()
    found=endpoint_devices(data, endpoint)
    if len(found)==1: return found[0]
    if len(found)>1: return None
    if endpoint=='1001': return 1
    legacy=re.fullmatch(r'110([1-7])', endpoint)
    if legacy: return int(legacy.group(1))+1
    return 1

def current_device(env):
    """这次通话属于哪台网关：
    · 出站（App 发起，通话音在 App 的 1003 端点上）→ 由 dialplan 用 XD_DEVICE 明确告知；
    · 入站（蜂窝来电，通话音就在网关端点上）→ 直接从 agi_channel 认出来。
    两者都拿不到时按设备 1（等同单设备时的老行为）。
    """
    value=get('XD_DEVICE')
    if re.fullmatch(r'\d{1,6}', value or ''): return int(value)
    device=device_from_channel(env.get('agi_channel',''))
    return 0 if device is None else device   # 端点冲突：按不存在的设备 0 处理（默认设置、录音不归任何设备）

def authorize(env, target):
    """【F1】这次呼叫能不能拨到 target 这台网关：只能拨**自己账号名下**的设备。

    【R2 修复 2026-10-31】策略表缺失/损坏时**一律拒绝**（含管理员端点 1003）：
    策略由服务端启动时+归属变更时原子写入，读不到只可能是异常状态；
    此时放行 1003 等于管理员能拨任意客户设备（用别人的 SIM 打电话）。宁可拨不出去，绝不越权。
    """
    data=policy()
    if not data:
        variable('XD_APPROVED','0')
        return
    owner=data.get('endpoints',{}).get(endpoint_of(env.get('agi_channel')),{}).get('owner')
    device_owner=data.get('devices',{}).get(str(target))
    allowed=owner is not None and device_owner == owner
    endpoint=(data.get('device_endpoints') or {}).get(str(target)) or ''
    # 两台设备共用一个网关端点时，拨出去到底是哪块板子说不清：一律拒绝（防止用别人的 SIM 打电话）。
    if allowed and endpoint and len(endpoint_devices(data, endpoint))>1:
        allowed=False
    variable('XD_APPROVED','1' if allowed else '0')
    if allowed:
        variable('XD_TARGET_ENDPOINT',endpoint)

def app_endpoint(env):
    """【F1】这通来电该振铃哪个账号的 App / 网页端点：设备 → 所属账号 → 该账号的端点。

    管理员（也是没登记账号的老部署）继续用 1003；普通账号没有端点就空串（只振铃 iPhone，
    绝不把别人的电话转给另一个账号的 App）。
    【F3 修复 2026-10-30】同时告诉拨号计划「要不要振铃 Groundwire 1002」：它只属于管理员账号，
    别人的设备来电绝不能振铃它。
    【R2 修复 2026-10-31】策略缺失、或设备未登记/未认领（归属无法验证）→ 全部变量给空：
    拨号计划跳过振铃直接进入留言/录音流程，绝不回退到管理员（原来缺策略会把客户的来电
    振到管理员的 iPhone 和 App 上）。管理员的正常来电不受影响：设备 1 已认领且 owner=admin。
    【H5 2026-11-05】额外给出 XD_WEB_ENDPOINT（账号的网页版 WebRTC 端点）：拨号计划把它和
    App 端点一起 Dial，网页开着就同时振铃；网页关掉没有 contact，自动只振铃 App。
    """
    data=policy()
    variable('XD_WEB_ENDPOINT','')
    device=device_from_channel(env.get('agi_channel',''),data)
    if not data:
        variable('XD_APP_ENDPOINT','')
        variable('XD_APP_FALLBACK','')
        return
    owner=data.get('devices',{}).get(str(device))
    admin=data.get('admin',1)
    if owner is None:
        # 设备未登记/未认领：归属无法验证，谁的 App 都不振铃。
        variable('XD_APP_ENDPOINT','')
        variable('XD_APP_FALLBACK','')
        return
    # 网页端点和 App 端点同属一个账号；没有网页端点（还没打开过 H5）时留空。
    web=(data.get('web_endpoints') or {}).get(str(owner))
    if web: variable('XD_WEB_ENDPOINT',web)
    if owner == admin:
        variable('XD_APP_ENDPOINT','1003')
        variable('XD_APP_FALLBACK','1002')
        return
    variable('XD_APP_FALLBACK','')
    for endpoint, info in data.get('endpoints',{}).items():
        # endpoints 里也有网页端点：它已经在 XD_WEB_ENDPOINT 里，不能再当 App 端点（同一个号会振铃两次）
        if info.get('owner') == owner and endpoint != web:
            variable('XD_APP_ENDPOINT',endpoint); return
    variable('XD_APP_ENDPOINT','')

def main():
    env={}
    for line in sys.stdin:
        if not line.strip(): break
        key,_,value=line.partition(':'); env[key]=value.strip()
    action=sys.argv[1] if len(sys.argv)>1 else 'policy'
    if action=='policy':
        # Fail closed: unavailable configuration preserves normal ringing.
        variable('XD_MODE','off'); variable('XD_DELAY',20); variable('XD_RECORDING','off')
        prefs=storage.settings_for(ROOT,current_device(env))
        variable('XD_MODE',prefs['answer_mode']); variable('XD_DELAY',prefs['answer_delay']); variable('XD_RECORDING',prefs['recording'])
        # 定时静音 / 关机（2026-11-30）：在时段里就不振铃任何人；XD_QUIET_ANSWER=1 时响一会儿后自动接听留言。
        # 关机时段的来电正常到不了这里（板子关着手机网络）；万一来了（板子没关成）按静音处理。
        # 出任何错都当不在时段里（照常振铃），不能因为读设置出错把电话吞掉。
        variable('XD_QUIET',''); variable('XD_QUIET_ANSWER','0')
        try:
            import quiet
            mode,_=quiet.active(prefs)
            if mode:
                variable('XD_QUIET',mode)
                variable('XD_QUIET_ANSWER','1' if quiet.config(prefs)['quiet_answer'] else '0')
        except Exception:
            pass
    elif action=='start':
        kind=sys.argv[2]
        number=get('XD_REMOTE') or env.get('agi_callerid','')
        direction=get('XD_DIRECTION') or 'inbound'
        ident=storage.start(ROOT,number,direction,kind,current_device(env))
        variable('XD_REC_ID',ident)
        variable('XD_REC_FILE',storage.path(ROOT,ident))
    elif action=='finish':
        ident=get('XD_REC_ID')
        if ident: storage.finish(ROOT,ident)
        variable('XD_REC_ID','')
    elif action=='authorize':
        target=sys.argv[2] if len(sys.argv)>2 else '1'
        if re.fullmatch(r'\d{1,6}',target): authorize(env,int(target))
        else: variable('XD_APPROVED','0')
    elif action=='appendpoint':
        app_endpoint(env)

if __name__=='__main__':
    try: main()
    except Exception:
        if len(sys.argv)>1 and sys.argv[1]=='authorize': variable('XD_APPROVED','0')
        else: variable('XD_VOICE_ERROR','1')
