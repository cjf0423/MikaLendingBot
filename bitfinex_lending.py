#!/usr/bin/env python3
"""
Bitfinex 自动放贷脚本
适用于青龙面板定时运行 · LLM V2.2

青龙环境变量（必填）：
  BFX_API_KEY        - Bitfinex API Key
  BFX_API_SECRET     - Bitfinex API Secret

青龙环境变量（选填，不填则使用下方默认值）：
  BFX_AI_MODE        - 0（默认）原策略照常执行；1 原策略照常执行，AI 只另发建议、不执行建议；2 通过安全检查后执行 LIMIT
  BFX_AI_BASE_URL    - OpenAI Responses 兼容接口根地址，含 /v1，例如 https://网关/v1
  BFX_AI_API_KEY     - AI 客户端密钥，非 Bitfinex 密钥；本机部署可用 @local 指向专用文件
  BFX_AI_MODEL       - 模型 ID（AI 模式必填，严格核对接口回报的模型与思考等级）
  BFX_AI_REASONING_EFFORT - none/minimal/low/medium/high（默认）/xhigh/max，需模型支持
  模式 2 按 AI 报价挂固定 LIMIT，忽略 FRR 定价；小额划转和定投仅由本地规则控制。
  无挂单且不足最低金额，或有单且本轮保留排队时，按开关划转扣除预留后低于金额阈值的余额。
  模式 2 跳过不足 0.01 USD 的零头、HOLD、异常和重挂轮次。划转回执确认后才可按开关定投。
  命令行 --preview 仅使用公开行情，不访问账户、不发送青龙通知。模式0是实盘旧策略，不是暂停！
  BFX_USE_FRR        - true（默认）按 FRR 加偏移定价；false 按 BFX_FIXED_RATE 挂 LIMIT
  BFX_FIXED_RATE     - 日利率百分数，不带 % 号。原策略关闭 FRR 时为固定价（默认 0.018）。
                       AI 建议和执行均用作最低报价（如 0.045 表示 0.045%/天），不改变原策略。
                       AI 需明确设置正数，最多四位小数，不超过 0.1000；全局硬限仍生效。
                       先保底，再与实际挂单比较；不因设置保底而主动撤单。
  BFX_FRR_OFFSET     - FRR 偏移值（%/天），例：-0.001 或 0.002，默认 0；关闭 FRR 则忽略
  BFX_FORCE_LIMIT    - true 时只挂 LIMIT，启用 FRR 时按 FRR 快照加偏移定价；
                       false（默认）且启用 FRR 时，非负偏移使用 FRRDELTAVAR
  BFX_PERIOD         - 挂单天数（2~120），默认 2
  BFX_RESERVE        - 预留资金 USD，默认 0
  BFX_REORDER_AMOUNT_THRESHOLD - 金额变化超过此 USD 金额时重挂，默认 1
  BFX_TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE - true 时将低于金额阈值的未挂出资金转至现货账户，默认 false
  BFX_DCA_ENABLED    - true 时在小额划转成功后自动市价买入指定标的，默认 false
  BFX_DCA_SYMBOL     - 定投标的，如 ETH、BTC，默认空（未设置则不买入）
"""

import hashlib
import hmac
import json
import math
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN

import requests

# ===== 脚本内固定配置 =====

SYMBOL = "fUSD"
MIN_OFFER_AMOUNT = 150.0
FRR_CHANGE_THRESHOLD = 0.002  # 日利率百分点；AI 调价以保底后目标与在挂单之差严格大于此值为准
DRY_RUN = False

# ===== 从青龙环境变量读取 =====

def _env_bool(name: str, default: bool) -> bool:
    """未设置时沿用默认值；填错时在任何资金操作之前停止。"""
    value = os.environ.get(name, str(default)).strip().lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"{name} 配置无效，请填写 true 或 false，已停止执行")


def _daily_pct(name: str, default: str, *, positive: bool = False) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"{name} 请填写日利率数字（不带 % 号）") from None
    if not math.isfinite(value) or (positive and value <= 0):
        raise ValueError(f"{name} 必须是有限数值" + ("且大于 0" if positive else ""))
    return value


import sys
PREVIEW = '--preview' in sys.argv[1:]
MODE = os.environ.get('BFX_AI_MODE','0').strip()
if MODE not in ('0','1','2'):
    raise SystemExit('BFX_AI_MODE 必须为 0/1/2；无效时不进行任何操作')
_AI_PHASE = False  # 模式1跑 AI 分析时置 True，期间禁止一切写请求

API_KEY        = os.environ.get("BFX_API_KEY", "")
API_SECRET     = os.environ.get("BFX_API_SECRET", "")
USE_FRR        = False if MODE == "2" else _env_bool("BFX_USE_FRR", True)
FORCE_LIMIT    = True if MODE == "2" else _env_bool("BFX_FORCE_LIMIT", False)
# 只读取当前模式需要的利率，未启用的配置即使填错也不影响本次执行。
FRR_OFFSET     = _daily_pct("BFX_FRR_OFFSET", "0") if USE_FRR else 0.0
FIXED_RATE     = None if (MODE == "2" or USE_FRR) else _daily_pct("BFX_FIXED_RATE", "0.018", positive=True)
# 单独保留 AI 的配置快照。模式 1 在原策略完成后才校验 AI 保底，模式 0 完全不变。
_AI_FIXED_RAW  = os.environ.get("BFX_FIXED_RATE") if MODE in ('1','2') else None
PERIOD         = int(os.environ.get("BFX_PERIOD", "2"))
RESERVE_AMOUNT = float(os.environ.get("BFX_RESERVE", "0"))
REORDER_AMOUNT_THRESHOLD = float(
    os.environ.get("BFX_REORDER_AMOUNT_THRESHOLD", "1")
)
TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE = (
    os.environ.get("BFX_TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE", "false")
    .strip()
    .lower()
    == "true"
)
DCA_ENABLED = (
    os.environ.get("BFX_DCA_ENABLED", "false")
    .strip()
    .lower()
    == "true"
)
DCA_SYMBOL = os.environ.get("BFX_DCA_SYMBOL", "").strip().upper()
# 模式 2 的独立本地资金规则；在写入前和青龙最新导出逐项核对。
_CASH_NAMES = ('BFX_TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE','BFX_DCA_ENABLED',
               'BFX_DCA_SYMBOL','BFX_REORDER_AMOUNT_THRESHOLD','BFX_RESERVE','BFX_PERIOD')
_CASH_CONFIG = {k:os.environ.get(k) for k in _CASH_NAMES} if MODE=='2' else {}
_CASH_MIN = Decimal('0.01')  # 本脚本忽略美元零头的策略，不是交易所公布的最低金额

# ===== 配置区结束 =====

API_BASE = "https://api.bitfinex.com"

# 青龙保留行情分档；手机通知显示账户和已成交明细。
_notify_lines = []

def log(msg: str):
    """打印日志并加入通知队列"""
    print(msg)
    _notify_lines.append(msg)

def _notice_credits(rows,now_ms):
    """仅列出仍在放贷中的出借方记录。VAR 的 RATE 是偏移，不是实收日息。"""
    if not isinstance(rows,list):raise ValueError('credits')
    items=[];total=Decimal(0)
    for row in rows:
        if not isinstance(row,list) or len(row)<14 or row[1]!=SYMBOL or row[2] not in (-1,0,1):
            raise ValueError('credit')
        if row[2]==-1 or row[7]!='ACTIVE':continue
        amount=Decimal(str(row[5]))
        if not amount.is_finite() or amount==0:raise ValueError('amount')
        if row[2]==0 and amount<0:continue
        amount=abs(amount);total+=amount
        period=int(row[12]);opened=int(row[13] or 0)
        remaining=max(0,period-(now_ms-opened)/86400000) if opened>0 else None
        term=f'预计剩余 {remaining:.1f} 天' if remaining is not None else f'期限 {period} 天'
        rate=Decimal(str(row[11]))*100 if row[11] is not None else None
        if rate is None or not rate.is_finite():
            detail='利率暂未提供'
        elif row[8]=='FIXED':
            detail=f'日息 {rate:.6f}% · 费前年化 {rate*365:.2f}%'
        elif row[8]=='VAR':
            detail=f'浮动 FRR {rate:+.6f}%/天（偏移）'
        else:
            detail='利率类型待核对'
        items.append(f'• ${amount:,.2f}  ·  {term}\n  {detail}')
    if not items:return '[已成交订单] 暂无放贷中订单'
    return '\n'.join([f'[已成交订单] {len(items)} 笔放贷中',*items,f'合计已借出：${total:,.2f}'])


def _notice_balances(wallets,offers):
    """总额与钱包可用分开；未提供可用余额时绝不以总额回填。"""
    total=free=locked=lend=None
    try:
        wallet,=[r for r in wallets if r[:2]==['funding',SYMBOL[1:]]]
        total=Decimal(str(wallet[2]))
        if not total.is_finite() or total<0:total=None
        if len(wallet)>4 and wallet[4] is not None:
            free=Decimal(str(wallet[4]))
            if not free.is_finite() or free<0:free=None
    except (TypeError,IndexError,ValueError,InvalidOperation):pass
    try:
        if not isinstance(offers,list):raise ValueError('offers')
        amounts=[]
        for o in offers:
            if not isinstance(o,list) or len(o)<5 or o[1]!=SYMBOL:raise ValueError('offer')
            a=Decimal(str(o[4]))
            if not a.is_finite():raise ValueError('amount')
            if a>0:amounts.append(a)
        locked=sum(amounts,Decimal(0))
    except (TypeError,IndexError,ValueError,InvalidOperation):pass
    reserve=Decimal(str(RESERVE_AMOUNT))
    if not reserve.is_finite() or reserve<0:reserve=None
    if None not in (free,locked,reserve):lend=max(Decimal(0),free+locked-reserve)
    def usd(value):return f'${value:,.2f}' if value is not None else '暂不可用'
    return (f'💰 放贷钱包 · USD\n总额 {usd(total)}  ·  可用 {usd(free)}\n'
            f'已挂出 {usd(locked)}  ·  预留 {usd(reserve)}\n可放贷（含已挂）{usd(lend)}')


def _notice_read(kind):
    # 仅在发通知时执行。路径常量白名单，不接受 URL、不跟随重定向，不重试。
    paths={'credits':'/v2/auth/r/funding/credits/'+SYMBOL,
           'offers':'/v2/auth/r/funding/offers/'+SYMBOL,'wallets':'/v2/auth/r/wallets'}
    if PREVIEW or not (API_KEY and API_SECRET) or kind not in paths:return None
    try:
        path=paths[kind]
        resp=requests.post(API_BASE+path,headers=bfx_auth_headers(path,{}),json={},
                           timeout=(3,5),allow_redirects=False)
        if resp.status_code!=200:return None
        rows=resp.json()
        if isinstance(rows,list) and all(isinstance(r,list) for r in rows):return rows
    except Exception as e:
        print(f'[通知] {kind} 只读查询异常：{type(e).__name__}')
    return None


def _notice_frr(pct_day):
    rate=Decimal(str(pct_day))
    if not rate.is_finite() or not 0<rate<100:raise ValueError('FRR')
    return f'📈 当前 FRR {rate:.6f}%/天  ·  费前年化 {rate*365:.2f}%'


def _notice_account(lines):
    # 正常时复用本轮模型看到的公开 FRR；提前跳过时补查。账户数据只在决策结束后拼入通知。
    if PREVIEW:return ()
    fr=next((x for x in lines if x.startswith('📈 当前 FRR ')),None)
    if not fr:
        try:fr=_notice_frr(Decimal(str(get_frr(SYMBOL)))*100)
        except Exception:fr='📈 当前 FRR 暂不可用'
    credits=_notice_read('credits')
    try:detail=_notice_credits(credits,int(time.time()*1000))
    except Exception:detail='[已成交订单] 暂时无法查询，请稍后核对'
    if API_KEY and API_SECRET:time.sleep(1.5)
    wallets=_notice_read('wallets')
    if API_KEY and API_SECRET:time.sleep(1.5)
    offers=_notice_read('offers')
    try:balance=_notice_balances(wallets,offers)
    except Exception:balance='💰 放贷钱包 · 余额暂不可用'
    return fr,detail,balance


def _notice_detail(lines,account=None):
    """行情分档只留在青龙日志，手机通知使用账户快照，保留 AI 依据与执行回执。"""
    display=[];inserted=False
    for entry in lines:
        if entry.startswith(('[行情]','≥','[日内]')) or (account and entry.startswith('📈 当前 FRR ')):
            continue
        if account and not inserted and entry.startswith(('[已有]','[AI]','[建议]','[执行]','[跳过]','[仅分析]')):
            display.extend(account);inserted=True
        display.append(entry)
    if account and not inserted:display.extend(account)
    out=[]
    sections={
        '[已有]':'📌 本轮决策前挂单',
        '[AI]':'🤖 AI 分析', '[执行]':'⚙️ 执行结果', '[停止]':'⚠️ 本轮中止',
        '[已成交订单]':'🏦 已成交订单', '[目标]':'🎯 挂单与余额', '[判断]':'⚙️ 策略判断',
    }
    seen=set()
    for entry in display:
        line=str(entry)
        if line.startswith(('💰 放贷钱包','📈 当前 FRR ')) and out:out.append('')
        # 不把异常响应正文或请求凭据重新转发到通知渠道。
        if line.startswith('[错误] 划转 HTTP 响应:'):
            line=line.split(' body=',1)[0]
        elif line.startswith(('[错误]','[警告]','[定投警告]','[定投错误]')):
            line=re.split(r'(?:：|: )(?=.{1,})',line,maxsplit=1)[0]+'（详见青龙日志）'
        for tag,heading in sections.items():
            if line.lstrip().startswith(tag) and tag not in seen:
                if out and out[-1].strip():out.append('')
                seen.add(tag)
                if tag=='[已成交订单]':
                    line=heading+' · '+line.lstrip()[len(tag):].strip()
                else:
                    out.append(heading)
                    line=line.lstrip('\n')
                break
        out.append(line)
    text='\n'.join(out).strip()
    for key in ('BFX_API_SECRET','BFX_API_KEY','BFX_AI_API_KEY'):
        secret=os.getenv(key,'').strip()
        if len(secret)>=8:text=text.replace(secret,'***')
    return text


def send_ql_notify(title: str):
    """保留原通知标题，AI 通知附只读账户信息；只关闭本任务的随机一言。"""
    try:
        from notify import send
        if PREVIEW:return
        account=None
        if title.startswith('Bitfinex AI ') and not any(x.startswith('[停止]') for x in _notify_lines):
            try:account=_notice_account(_notify_lines)
            except Exception as e:
                print('[通知] 账户快照不可用：'+type(e).__name__)
                account=('⚠️ 本轮账户快照不可用',)
        body=_notice_detail(_notify_lines,account)
        # 订单较多时按行拆分，避免 Telegram 4096 字符上限截掉执行回执。
        chunks=[];piece=''
        for line in (body or '本轮无明细，请查看青龙任务日志。').splitlines(keepends=True):
            if piece and len((piece+line).encode('utf-16-le'))>7500:
                chunks.append(piece.rstrip());piece=''
            piece+=line
        if piece.strip():chunks.append(piece.rstrip())
        for index,chunk in enumerate(chunks,1):
            subject=title if len(chunks)==1 else f'{title} · {index}/{len(chunks)}'
            send(subject,chunk,HITOKOTO='false')
        print('[通知] 已发送青龙通知')
    except Exception as e:
        print('[通知] 发送失败：'+type(e).__name__)


# ─── Bitfinex API ─────────────────────────────────────────────────────────────

def bfx_auth_headers(path: str, body: dict) -> dict:
    return bfx_auth_headers_for_json(path, json.dumps(body))


def bfx_auth_headers_for_json(path: str, body_json: str) -> dict:
    if PREVIEW or (DRY_RUN and path.startswith('/v2/auth/w/')):
        raise RuntimeError('预览/模拟禁止该请求')
    if MODE=='2' or _AI_PHASE:
        if path.startswith('/v2/auth/w/'):
            _execution_allowed()
            if path not in ('/v2/auth/w/funding/offer/submit','/v2/auth/w/funding/offer/cancel'):
                raise StopAI('禁止 AI 进行其他资金操作')
            obj=json.loads(body_json)
            if path.endswith('/submit'):
                check(obj.get('type')=='LIMIT' and obj.get('symbol')==SYMBOL and obj.get('period')==PERIOD and
                      max(_LO,_ai_floor())<=Decimal(obj['rate'])*100<=_HI and Decimal(obj['amount'])>=Decimal(str(MIN_OFFER_AMOUNT)), '签名前校验失败')
            else:check(set(obj)=={'id'} and type(obj['id']) is int and obj['id']>0,'禁止未指定 ID 的撤单')
        elif path not in ('/v2/auth/r/funding/offers/'+SYMBOL,'/v2/auth/r/wallets',
                         '/v2/auth/r/funding/credits/'+SYMBOL):
            raise StopAI('非授权读取路径')
    return _sign_checked_request(path,body_json)


def _sign_checked_request(path,body_json):
    # 此函数只处理已通过相应路径校验的请求。公共 AI 入口永不接受划转或现货交易。
    if PREVIEW or (DRY_RUN and path.startswith('/v2/auth/w/')):
        raise RuntimeError('预览/模拟禁止该请求')
    if _AI_PHASE and path.startswith('/v2/auth/w/'):
        raise StopAI('禁止分析阶段写入')
    nonce = str(int(time.time() * 1000000))
    sig_payload = f"/api{path}{nonce}{body_json}"
    signature = hmac.new(
        API_SECRET.encode("utf-8"),
        sig_payload.encode("utf-8"),
        hashlib.sha384,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "bfx-apikey": API_KEY,
        "bfx-nonce": nonce,
        "bfx-signature": signature,
    }

def get_frr(symbol: str = "fUSD") -> float:
    url = f"https://api-pub.bitfinex.com/v2/tickers?symbols={symbol}"
    resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    return float(resp.json()[0][1])

def get_wallet_balance(currency: str = "USD") -> float:
    path = "/v2/auth/r/wallets"
    headers = bfx_auth_headers(path, {})
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json={}, timeout=10)
    resp.raise_for_status()
    for w in resp.json():
        if w[0] == "funding" and w[1] == currency:
            return float(w[4] if w[4] is not None else w[2])
    return 0.0

def get_explicit_funding_available_balance(currency: str = "USD"):
    """仅返回交易所明确给出的 funding 可用余额；未知时返回 None。"""
    path = "/v2/auth/r/wallets"
    headers = bfx_auth_headers(path, {})
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json={}, timeout=10)
    resp.raise_for_status()
    for w in resp.json():
        if w[0] == "funding" and w[1] == currency:
            if len(w) > 4 and w[4] is not None:
                return Decimal(str(w[4]))
            return None
    return None


def format_transfer_amount(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)


def transfer_funding_to_exchange(currency: str, amount: Decimal, *, _local_sign=None):
    """将 funding 钱包中的可用资金划转到 exchange（现货）钱包。"""
    amount = format_transfer_amount(amount)
    if amount <= 0:
        raise ValueError("划转金额必须大于 0")

    path = "/v2/auth/w/transfer"
    body = {
        "from": "funding",
        "to": "exchange",
        "currency": currency,
        "amount": format(amount, "f"),
    }
    body_json = json.dumps(body)
    headers = (bfx_auth_headers_for_json(path, body_json) if _local_sign is None
               else _local_sign(path,body_json))
    resp = requests.post(
        f"{API_BASE}{path}", headers=headers, data=body_json, timeout=10, allow_redirects=False
    )
    if _local_sign is not None and resp.status_code!=200:
        raise StopAI('小额划转未获确认，请核对钱包；本轮不定投、不重试')
    # [修复 #6] HTTP 非 2xx 时安全记录响应正文后重新抛出，不重试
    try:
        resp.raise_for_status()
    except requests.HTTPError:
        try:
            body_text = resp.text
        except Exception as body_error:
            body_text = f"<unavailable: {body_error}>"
        limit = 2048
        suffix = " …[truncated]" if len(body_text) > limit else ""
        log(
            f"[错误] 划转 HTTP 响应: "
            f"status={resp.status_code} body={repr(body_text[:limit] + suffix)}"
        )
        raise

    result = resp.json()
    if not isinstance(result, list) or len(result) < 8 or result[6] != "SUCCESS":
        raise RuntimeError(f"划转未成功：{result}")

    transfer = result[4]
    if not isinstance(transfer, list) or len(transfer) < 8:
        raise RuntimeError(f"划转响应格式异常：{result}")
    if transfer[1] != "funding" or transfer[2] != "exchange":
        raise RuntimeError(f"划转钱包方向异常：{result}")
    if transfer[4] != currency or transfer[5] is not None:
        raise RuntimeError(f"划转币种异常：{result}")
    if Decimal(str(transfer[7])) != amount:
        raise RuntimeError(f"划转金额异常：{result}")

    log(f"[划转] 已从 funding 转入现货账户: {amount:.8f} {currency}")


def dca_market_buy(target_crypto: str, usd_amount: Decimal, *, _local_sign=None):
    """
    定投：在现货账户（Exchange）按市价买入指定币种。
    以本次已确认划转金额估算市价买入数量；成交价和手续费会随行情变化。
    如果金额太小低于交易所最小交易量，捕获并友好跳过。
    """
    if not DCA_ENABLED:
        return
    if not target_crypto:
        log("[定投] 已启用定投但未设置 BFX_DCA_SYMBOL，跳过买入")
        return
    if usd_amount <= 0:
        log("[定投] 划转金额 <= 0，跳过买入")
        return

    pair = f"t{target_crypto}USD"
    log(f"[定投] 准备使用划转的 {usd_amount:.4f} USD 市价买入 {target_crypto} (交易对: {pair})")

    if DRY_RUN:
        log(f"[DRY RUN] 跳过实际定投买入")
        return

    # 1. 查询当前市价以计算买入数量
    try:
        url = f"https://api-pub.bitfinex.com/v2/ticker/{pair}"
        resp = requests.get(url, timeout=10, allow_redirects=False)
        resp.raise_for_status()
        if resp.status_code!=200:raise ValueError('ticker HTTP')
        ticker = resp.json()
        if not isinstance(ticker, list) or len(ticker) < 7:
            log(f"[定投警告] {pair} 行情数据格式异常 (长度={len(ticker) if isinstance(ticker, list) else 'N/A'})，跳过本次定投")
            return
        # ticker 结构: [BID, BID_SIZE, ASK, ASK_SIZE, DAILY_CHANGE, DAILY_CHANGE_RELATIVE, LAST_PRICE, ...]
        ask_price = float(ticker[2])  # 用卖一价估算买入数量
        if ask_price <= 0 and _local_sign is None:
            ask_price = float(ticker[6])  # 降级到最新成交价
    except Exception as e:
        log(f"[定投警告] 获取 {pair} 行情失败，跳过本次定投: {e}")
        return

    if not math.isfinite(ask_price) or ask_price <= 0:
        log(f"[定投警告] 价格异常 ({ask_price})，跳过本次定投")
        return

    # 2. 计算可购买的基础代币数量 (例如 ETH 数量)
    # Bitfinex 大多数代币支持 8 位小数，稍微留一点滑点余量 (比如 99.5%) 避免市价单因价格波动导致余额不足
    est_crypto_amount = (usd_amount * Decimal("0.995")) / Decimal(str(ask_price))
    # 向下截断到 8 位小数
    crypto_amount = est_crypto_amount.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)

    if crypto_amount <= Decimal("0"):
        log(f"[定投跳过] 计算出的买入数量过小 ({crypto_amount})，跳过本次定投")
        return

    log(f"[定投] 当前卖一价 ~{ask_price:.2f} USD，计划买入 {crypto_amount:.8f} {target_crypto} (约 {usd_amount * Decimal('0.995'):.4f} USD)")

    # 3. 提交市价单
    path = "/v2/auth/w/order/submit"
    body = {
        "type": "EXCHANGE MARKET",
        "symbol": pair,
        "amount": format(crypto_amount, "f"),  # 正数表示买入
    }
    body_json = json.dumps(body)
    headers = (bfx_auth_headers_for_json(path, body_json) if _local_sign is None
               else _local_sign(path,body_json,Decimal(str(ask_price))))

    try:
        resp = requests.post(
            f"{API_BASE}{path}", headers=headers, data=body_json, timeout=10, allow_redirects=False
        )
        # 即使返回 4xx/500，也解析正文以防是业务拒绝（如 minimum order size）
        result = None
        try:
            result = resp.json()
        except Exception:
            pass

        if resp.status_code != 200:
            err_msg = resp.text[:300]
            # 常见情况：金额太小，交易所拒绝
            if "minimum size" in err_msg.lower() or "not enough balance" in err_msg.lower() or "amount" in err_msg.lower():
                log(f"[定投跳过] 交易所拒绝下单（通常因金额太小低于最小交易量）: {err_msg}")
                return
            log(f"[定投警告] 下单失败 HTTP {resp.status_code}: {err_msg}")
            return

        # 验证 notification
        notif = result
        if isinstance(result, list) and len(result) > 0 and isinstance(result[0], list):
            notif = result[0]
        if isinstance(notif, list) and len(notif) >= 7:
            status = notif[6]
            text = notif[7] if len(notif) > 7 else ""
            if status == "SUCCESS":
                log(f"[定投] 市价买单已提交 {crypto_amount:.8f} {target_crypto}，实际成交以交易所为准")
            else:
                log(f"[定投跳过] 下单被交易所拒绝 ({status}: {text})，可能是金额太小低于最小限额")
        else:
            log(f"[定投] 下单响应: {result}")
    except Exception as e:
        log(f"[定投警告] 下单请求异常，跳过本次定投: {e}")



def maybe_transfer_small_uncommitted_to_exchange(
    active_offers, currency: str, target_amount: float
):
    """在无需重挂时，将低于阈值的未挂出 funding 余额转入现货账户。"""
    if not TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE:
        return None
    if len(active_offers) != 1:
        return None
    if REORDER_AMOUNT_THRESHOLD <= 0:
        log("[划转] 金额阈值必须大于 0，跳过小额划转")
        return False
    if DRY_RUN:
        log("[DRY RUN] 跳过实际小额划转")
        return None

    existing_amount = abs(Decimal(str(active_offers[0][4])))
    amount_delta = Decimal(str(target_amount)) - existing_amount
    threshold = Decimal(str(REORDER_AMOUNT_THRESHOLD))
    if not Decimal("0") < amount_delta < threshold:
        return None

    try:
        available_balance = get_explicit_funding_available_balance(currency)
    except Exception as e:
        log(f"[错误] 获取可用 funding 余额失败，跳过小额划转：{e}")
        return False

    if available_balance is None:
        log("[错误] 未取得明确的 funding 可用余额，跳过小额划转")
        return False

    reserve = Decimal(str(RESERVE_AMOUNT))
    transferable = min(amount_delta, max(Decimal("0"), available_balance - reserve))
    transferable = format_transfer_amount(transferable)
    if transferable <= 0:
        log("[划转] 扣除预留后没有可划转的未挂出余额")
        return None

    try:
        transfer_funding_to_exchange(currency, transferable)
    except (InvalidOperation, ValueError, requests.RequestException, RuntimeError) as e:
        log(f"[错误] 小额划转失败：{e}")
        return False

    # 划转成功后，如果启用了定投，则使用划转出来的这笔金额买入指定代币
    if DCA_ENABLED and DCA_SYMBOL:
        try:
            dca_market_buy(DCA_SYMBOL, transferable)
        except Exception as e:
            log(f"[定投错误] 定投执行异常（不影响划转结果）：{e}")

    return True


def get_active_offers(symbol: str) -> list:
    path = f"/v2/auth/r/funding/offers/{symbol}"
    headers = bfx_auth_headers(path, {})
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json={}, timeout=10)
    resp.raise_for_status()
    return resp.json()

def get_active_credits(symbol: str) -> list:
    """获取已成交（放贷中）的订单"""
    path = f"/v2/auth/r/funding/credits/{symbol}"
    headers = bfx_auth_headers(path, {})
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json={}, timeout=10)
    resp.raise_for_status()
    return resp.json()

def cancel_all_funding_offers(symbol: str):
    """[修复 #3] 撤单后验证 notification 业务状态"""
    path = "/v2/auth/w/funding/offer/cancel/all"
    body = {"currency": symbol.lstrip("f")}
    headers = bfx_auth_headers(path, body)
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json=body, timeout=10)
    resp.raise_for_status()
    result = resp.json()
    # Bitfinex notification 格式: [MTS, TYPE, MESSAGE_ID, null, null, null, STATUS, TEXT]
    # 或嵌套在外层数组中
    notif = result
    if isinstance(result, list) and len(result) > 0 and isinstance(result[0], list):
        notif = result[0]
    if not isinstance(notif, list) or len(notif) < 7:
        raise RuntimeError(f"撤单响应格式异常，无法确认成功: {result}")
    notif_type = notif[1] if len(notif) > 1 else None
    notif_status = notif[6] if len(notif) > 6 else None
    if notif_type != "foc_all-req" or notif_status != "SUCCESS":
        raise RuntimeError(
            f"撤单 notification 未确认成功: type={notif_type} status={notif_status} raw={result}"
        )
    log("[撤单] 已取消所有未成交挂单（notification 确认 SUCCESS）")

def calc_target_rate(use_frr, frr_offset, fixed_rate, current_frr):
    MIN_RATE = 0.000001
    if use_frr and not FORCE_LIMIT and frr_offset >= 0:
        offer_type = "FRRDELTAVAR"
        offer_rate = frr_offset / 100
        rate_desc  = f"FRRDELTAVAR 偏移 {frr_offset:+.3f}%/天（服务端浮动）"
    elif use_frr:
        offer_type = "LIMIT"
        offer_rate = current_frr + (frr_offset / 100)
        rate_desc  = f"LIMIT {offer_rate*100:.6f}%/天（FRR {current_frr*100:.6f}% {frr_offset:+.3f}%）"
    else:
        offer_type = "LIMIT"
        offer_rate = fixed_rate / 100
        rate_desc  = f"LIMIT 固定 {fixed_rate:.6f}%/天"
    if offer_type == "LIMIT" and offer_rate < MIN_RATE:
        log(f"[警告] 利率过低，已调整为最低值 {MIN_RATE}")
        offer_rate = MIN_RATE
    return offer_type, offer_rate, rate_desc

def needs_reorder(active_offers, target_type, target_rate, target_amount, target_period):
    if not active_offers:
        return True, "无挂单，需要新建"
    if len(active_offers) > 1:
        return True, f"存在 {len(active_offers)} 笔挂单，合并重挂"
    o = active_offers[0]
    ex_type   = o[6]
    ex_rate   = float(o[14])
    ex_amount = abs(float(o[4]))
    ex_period = int(o[15])
    if ex_type != target_type:
        return True, f"类型变更 {ex_type} → {target_type}"
    if ex_period != target_period:
        return True, f"天数变更 {ex_period} → {target_period}"
    if abs(ex_amount - target_amount) > REORDER_AMOUNT_THRESHOLD:
        return True, f"金额变化 {ex_amount:.2f} → {target_amount:.2f}"
    if target_type == "FRRDELTAVAR":
        if abs(ex_rate - target_rate) < 1e-9:
            return False, "FRRDELTAVAR 无变化，保持现有挂单"
        return True, "FRRDELTAVAR 偏移值变更"
    rate_chg = abs(ex_rate - target_rate) * 100
    if rate_chg > FRR_CHANGE_THRESHOLD:
        return True, f"利率变动 {rate_chg:.4f}%/天 超过阈值"
    return False, f"利率变动 {rate_chg:.4f}%/天 未超阈值，保持现有挂单"

def submit_funding_offer(symbol, amount, period, offer_type, offer_rate, rate_desc):
    """[修复 #5] 提交后验证 notification 业务状态"""
    if FORCE_LIMIT and offer_type != "LIMIT":
        raise ValueError("BFX_FORCE_LIMIT 已启用，拒绝提交非 LIMIT 放贷挂单")
    path = "/v2/auth/w/funding/offer/submit"
    body = {
        "type": offer_type, "symbol": symbol,
        "amount": str(Decimal(str(amount)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)),
        "rate":   format(offer_rate, ".10f"),
        "period": period, "flags": 0,
    }
    log(f"[下单] {rate_desc} | 金额={amount:.2f} 天数={period}d")
    if DRY_RUN:
        log("[DRY RUN] 跳过实际下单")
        return
    headers = bfx_auth_headers(path, body)
    resp = requests.post(f"{API_BASE}{path}", headers=headers, json=body, timeout=10)
    resp.raise_for_status()
    result = resp.json()
    # Bitfinex notification 格式: [MTS, TYPE, MESSAGE_ID, null, OFFER_DATA, null, STATUS, TEXT]
    notif = result
    if isinstance(result, list) and len(result) > 0 and isinstance(result[0], list):
        notif = result[0]
    if not isinstance(notif, list) or len(notif) < 7:
        raise RuntimeError(f"下单响应格式异常，无法确认成功: {result}")
    notif_type = notif[1] if len(notif) > 1 else None
    notif_status = notif[6] if len(notif) > 6 else None
    if notif_type != "fon-req" or notif_status != "SUCCESS":
        raise RuntimeError(
            f"下单 notification 未确认成功: type={notif_type} status={notif_status} raw={result}"
        )
    log(f"[结果] 下单成功（notification 确认 SUCCESS）")


# ─── 主流程 ───────────────────────────────────────────────────────────────────

def main():
    if not API_KEY or not API_SECRET:
        log("[错误] 请设置 BFX_API_KEY 和 BFX_API_SECRET 环境变量")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    currency = SYMBOL.lstrip("f")

    log("=" * 50)
    log(f"Bitfinex 自动放贷 | {time.strftime('%Y-%m-%d %H:%M:%S')}")
    log(
        f"币种: {SYMBOL} | FRR模式: {USE_FRR} | 强制LIMIT: {FORCE_LIMIT} | 天数: {PERIOD} | "
        f"预留: {RESERVE_AMOUNT} | 金额重挂阈值: {REORDER_AMOUNT_THRESHOLD} | "
        f"小额转现货: {TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE} | "
        f"定投: {DCA_ENABLED} (标的: {DCA_SYMBOL or '未设置'})"
    )
    log("=" * 50)

    # 1. 获取 FRR
    current_frr = 0.0
    try:
        current_frr = get_frr(SYMBOL)
        frr_pct = current_frr * 100
        log(f"[FRR] 当前 FRR = {frr_pct:.6f}%/天（年化约 {frr_pct*365:.2f}%）")
    except Exception as e:
        if USE_FRR:
            log(f"[错误] 获取 FRR 失败：{e}")
            send_ql_notify("Bitfinex 放贷 ❌")
            return
        log(f"[警告] 获取 FRR 失败（不影响固定利率模式）：{e}")

    # 2. 显示已成交订单
    try:
        credits = get_active_credits(SYMBOL)
        log(_notice_credits(credits,int(time.time()*1000)))
    except Exception as e:
        log(f"[警告] 获取已成交订单失败：{e}")

    log("")

    # 3. 计算目标利率
    target_type, target_rate, rate_desc = calc_target_rate(
        USE_FRR, FRR_OFFSET, FIXED_RATE, current_frr
    )
    log(f"[目标] {rate_desc}")

    # 4. 查询余额和挂单
    try:
        balance = get_wallet_balance(currency)
    except Exception as e:
        log(f"[错误] 获取余额失败：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    # [修复 #1] get_active_offers 失败时记录错误并返回，不伪造空列表
    try:
        active_offers = get_active_offers(SYMBOL)
    except Exception as e:
        log(f"[错误] 获取挂单失败，无法确定当前状态，停止执行：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    locked_amount  = sum(abs(float(o[4])) for o in active_offers)
    total_available = balance + locked_amount - RESERVE_AMOUNT

    log(f"[余额] 钱包可用: {balance:.2f} | 已挂出: {locked_amount:.2f} | 预留: {RESERVE_AMOUNT:.2f} | 可放贷: {total_available:.2f}")

    if active_offers:
        for o in active_offers:
            o_type   = o[6]
            o_rate   = float(o[14]) * 100
            o_amount = abs(float(o[4]))
            o_period = int(o[15])
            log(f"[挂单] {o_type} | {o_amount:.2f} {currency} | {o_rate:.6f}%/天 | {o_period}天")

    # 5. 判断是否需要重挂
    need, reason = needs_reorder(
        active_offers, target_type, target_rate, total_available, PERIOD
    )
    log(f"[判断] {'⚡ 需要重挂' if need else '✅ 无需重挂'} — {reason}")

    if not need:
        transfer_result = maybe_transfer_small_uncommitted_to_exchange(
            active_offers, currency, total_available
        )
        if transfer_result is False:
            send_ql_notify("Bitfinex 放贷 ❌")
            return
        if transfer_result is True:
            log("[完成] 保持现有挂单，小额未挂出余额已转入现货账户")
        else:
            log("[完成] 现有挂单无变化，跳过")
        send_ql_notify("Bitfinex 放贷 ✅")
        return

    # 6. 撤单 — [修复 #2] 任何异常都通知并返回，禁止后续下单
    try:
        cancel_all_funding_offers(SYMBOL)
    except Exception as e:
        log(f"[错误] 取消挂单失败，停止执行：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    log("[等待] 撤单确认中，等待 5 秒...")
    time.sleep(5)

    # [修复 #4] 撤单后重新读取 active offers，确认已全部撤除
    try:
        remaining_offers = get_active_offers(SYMBOL)
    except Exception as e:
        log(f"[错误] 撤单后无法确认挂单状态，停止执行：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    if remaining_offers:
        log(f"[错误] 撤单后仍有 {len(remaining_offers)} 笔挂单未消失，停止执行")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    # 7. 重新查余额
    try:
        balance = get_wallet_balance(currency)
    except Exception as e:
        log(f"[错误] 撤单后获取余额失败：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    available = balance - RESERVE_AMOUNT
    log(f"[余额] 撤单后可放贷: {available:.2f} {currency}")

    if available < MIN_OFFER_AMOUNT:
        log(f"[跳过] 可放贷金额 {available:.2f} 低于最低限额 {MIN_OFFER_AMOUNT:.2f}")
        # 金额不够挂单：仅当金额严格小于阈值时转到现货；≥阈值则留着等攒够再放贷
        if (TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE
                and 0 < available < REORDER_AMOUNT_THRESHOLD
                and not DRY_RUN):
            log(f"[划转] 余额 {available:.2f} < 阈值 {REORDER_AMOUNT_THRESHOLD:.2f}，转入现货账户")
            transfer_amount = format_transfer_amount(Decimal(str(available)))
            if transfer_amount > 0:
                try:
                    transfer_funding_to_exchange(currency, transfer_amount)
                    if DCA_ENABLED and DCA_SYMBOL:
                        try:
                            dca_market_buy(DCA_SYMBOL, transfer_amount)
                        except Exception as e:
                            log(f"[定投错误] 定投执行异常（不影响划转结果）：{e}")
                except (InvalidOperation, ValueError, requests.RequestException, RuntimeError) as e:
                    log(f"[错误] 小额划转失败：{e}")
        elif available >= REORDER_AMOUNT_THRESHOLD:
            log(f"[等待] 余额 {available:.2f} ≥ 阈值 {REORDER_AMOUNT_THRESHOLD:.2f}，保留在 funding 等待攒够放贷")
        send_ql_notify("Bitfinex 放贷 ⚠️")
        return

    # 8. 提交新挂单
    try:
        submit_funding_offer(
            symbol=SYMBOL, amount=available, period=PERIOD,
            offer_type=target_type, offer_rate=target_rate, rate_desc=rate_desc,
        )
    except Exception as e:
        log(f"[错误] 下单失败：{e}")
        send_ql_notify("Bitfinex 放贷 ❌")
        return

    log("[完成] 放贷挂单已提交 ✅")
    send_ql_notify("Bitfinex 放贷 ✅")


# =================== 青龙 LLM V2 · 与上方原版 main 隔离 ===================
import re
import fcntl
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from datetime import timezone, timedelta
from statistics import median

_CST = timezone(timedelta(hours=8))
_D, _H, _F = 86400000, 3600000, 300000
_ROOT = Path('/ql/data/config/.bfx-lending-v2') if Path('/ql/data/config').is_dir() else Path.home()/'.bfx-lending-v2'
_LO, _HI = Decimal('0.0201'), Decimal('0.1000')

class StopAI(Exception):
    """仅限可公开的错误信息；任何失败都不进入原策略。"""


def check(ok, reason):
    if not ok:
        raise StopAI(reason)


def num(x):
    check(type(x) in (float,int) and math.isfinite(x), '市场数据数值异常')
    return x


def pct(x):
    return round(num(x)*100, 8)


def when(ms, fmt='%m-%d %H:%M'):
    return datetime.fromtimestamp(ms/1000, _CST).strftime(fmt)


def atomic_state(path, value):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with tempfile.NamedTemporaryFile('w',dir=path.parent, encoding='utf-8',delete=False) as f:
        json.dump(value,f,ensure_ascii=False,allow_nan=False); f.flush(); os.fsync(f.fileno())
    os.replace(f.name, path)


def public(path):
    r=requests.get('https://api-pub.bitfinex.com/v2/'+path, timeout=(5,15),allow_redirects=False)
    check(r.status_code==200,f'行情请求失败 HTTP {r.status_code}')
    data=r.json()
    check(isinstance(data,list) and (not data or data[0]!='error'),'行情响应格式异常')
    return data


def candles(frame,begin,end,step):
    limit=(end-begin)//step+2
    path=f'candles/trade:{frame}:{SYMBOL}:p{PERIOD}/hist?start={begin}&end={end-1}&limit={limit}'
    data=public(path); out={}
    for x in data:
        check(isinstance(x,list) and len(x)==6,'K 线结构无效')
        t,o,c,h,l,v=x
        check(type(t) is int and t%step==0 and begin<=t<end and t not in out,'K 线时间异常')
        check(0<num(l)<=min(num(o),num(c))<=max(o,c)<=num(h)<1 and num(v)>0,'K 线数值异常')
        out[t]=x
    check(out and len(out)<limit,'行情缺失或截断')
    return [out[t] for t in sorted(out)]


def daily_window(five,hour,mid):
    # 北京时间自然日。无成交时段留在分母中；全日无资料或两个粒度互相矛盾时不做推断。
    grouped={}
    for row in five:
        if row[0]<mid:grouped.setdefault(row[0]//_H*_H,[]).append(row)
    last={r[0]:r for r in hour if r[0]>=mid-10*_D}
    check(set(last)==set(grouped),'小时线和五分钟线时段不一致')
    for t,r in last.items():
        sub=grouped[t]
        check(abs(sum(z[5] for z in sub)-r[5])<=0.03 and max(z[3] for z in sub)==r[3], '跨周期量价核对失败')
    days=[]
    for i in range(30):
        a=mid-(30-i)*_D
        d=[z for z in hour if a<=z[0]<a+_D]; check(d,'有完整自然日缺少行情')
        f=[z for z in five if a<=z[0]<a+_D]
        day={'date':when(a,'%Y-%m-%d'),'high':pct(max(t[3] for t in d)), 'vol':round(sum(t[5] for t in d),2)}
        if f:
            peak=max(f,key=lambda t:t[5]);day.update(open=pct(f[0][1]),close=pct(f[-1][2]),low=pct(min(t[4] for t in f)),
              peak_5m=when(peak[0],'%H:%M'),peak_5m_usd=round(peak[5],2),peak_5m_high=pct(peak[3]),
              block_high=[pct(max((t[3] for t in f if a+j*_H<=t[0]<a+(j+6)*_H),default=0)) for j in (0,6,12,18)])
        days.append(day)
    return days


def thresholds(days):
    # 第三低日高表示至少 8/10 达到的参考门槛。异常高点不直接成为报价。
    highs=sorted(Decimal(str(t['high'])) for t in days[-10:]); ref=highs[2]
    check(_LO<ref<=_HI,'8/10 参考位超出策略范围，保留现状')
    # 邻近的重复高位作为保守基准；允许模型主动给出较低报价，但不能被两个低息日拖到谷底。
    band=min(x for x in highs if x>=ref*Decimal('0.90'))
    low=max(_LO,(band*Decimal('0.86')).quantize(Decimal('0.0001'),rounding=ROUND_DOWN))
    high=min(_HI,(ref*Decimal('0.995')).quantize(Decimal('0.0001'),rounding=ROUND_DOWN))
    check(low<=high,'安全区间为空')
    return low,high,ref,band


def _trades_segment(early,late,deadline,quota):
    # 分页边界按毫秒重叠；按真实成交 ID 去重。每分钟最多 12 次，留出余量。
    result={};end=late-1
    while end>=early:
        now=time.monotonic()
        if quota: time.sleep(max(0,quota[-1]+5.2-now))
        check(time.monotonic()<deadline,'逐笔数据采集达到时间上限')
        quota.append(time.monotonic())
        rows=public(f'trades/{SYMBOL}/hist?start={early}&end={end}&limit=10000')
        check(len(rows)<=10000, '逐笔数据过长')
        for rec in rows:
            check(isinstance(rec,list) and len(rec)>=5,'逐笔结构错误')
            tid,t,amount,rate,p=rec[:5]
            check(type(tid) is int and type(t) is int and early<=t<=end,'逐笔时间错误')
            if p==PERIOD:
                check(num(rate)>0 and num(amount)!=0, '成交数据异常')
                result[tid]=(t,abs(amount),pct(rate))
        if len(rows)<10000:break
        oldest=min(z[1] for z in rows)
        check(oldest<end,'逐笔分页无法前进')
        end=oldest
    return list(result.values())


def peak_rates(five,mid,levels):
    # 只取达到最低候选档的历史区间，核对整根量价，按真实成交率分档，不把整根金额都算成高息。
    levels=sorted(set(levels)); deadline=time.monotonic()+185; quota=[]
    stats={str(x):{'n':0,'usd':0.0,'days':0} for x in levels}
    for i in range(10):
        a=mid-(10-i)*_D; bars=[z for z in five if a<=z[0]<a+_D and pct(z[3])>=levels[0]]
        if not bars:continue
        tag=hashlib.sha256(json.dumps([SYMBOL,PERIOD,levels,bars],separators=(',',':')).encode()).hexdigest()
        path=_ROOT/'cache'/f'{SYMBOL}-{PERIOD}-{a}-{tag[:16]}.json'
        cached=None
        if path.is_file():
            try:
                obj=json.loads(path.read_text()); c=obj['buckets']
                if obj['tag']==tag and set(c)==set(stats) and all(type(v[0]) is int and v[0]>=0 and 0<=num(v[1])<=sum(z[5] for z in bars)+.1 for v in c.values()):cached=c
            except (ValueError,KeyError,IndexError,TypeError,StopAI): pass
        if cached is None:
            intervals=[]
            for bar in bars:
                if intervals and bar[0]-intervals[-1][1]<=45*60000:
                    intervals[-1][1]=bar[0]+_F
                else:intervals.append([bar[0],bar[0]+_F])
            chosen=[]; groups={}
            for begin,stop in intervals:
                for t,amt,rate in _trades_segment(begin,stop,deadline,quota):
                    groups.setdefault(t//_F*_F,[]).append((amt,rate))
            for t,o,c,h,l,v in bars:
                ticks=groups.get(t,[])
                check(ticks and abs(sum(q for q,r in ticks)-v)<.03 and max(r for q,r in ticks)==pct(h),'逐笔与五分钟线不一致，跳过本次')
                chosen.extend(ticks)
            cached={str(x):[sum(r>=x for q,r in chosen),round(sum(q for q,r in chosen if r>=x),2)] for x in levels}
            atomic_state(path,{'tag':tag,'buckets':cached})
        for key,(n,amt) in cached.items():
            stats[key]['n']+=n;stats[key]['usd']+=amt;stats[key]['days']+=int(n>0)
    total=sum(z[5] for z in five if z[0]<mid)
    for k,obj in stats.items():
        obj['usd']=round(obj['usd'],2); obj['share_pct']=round(100*obj['usd']/total,3)
        check(obj['days']==len({(t[0]+8*_H)//_D for t in five if t[0]<mid and pct(t[3])>=float(k)}),'分档覆盖天数核对失败')
    return stats


def _recent(five,start,rate):
    part=[x for x in five if x[0]>=start]
    return {'high':max((pct(z[3]) for z in part),default=None),'usd':round(sum(z[5] for z in part),2),
            'last_trade_5m':when(part[-1][0]) if part else None,'high_5m_count':sum(pct(z[3])>=rate for z in part)}


def market():
    check(2<=PERIOD<=120,'期限无效')
    end=int(time.time()//300)*_F;mid=(end+8*_H)//_D*_D-8*_H
    five=candles('5m',mid-10*_D,end,_F);hour=candles('1h',mid-30*_D,mid,_H)
    days=daily_window(five,hour,mid);lo,hi,ref,band=thresholds(days)
    levels=sorted({float((band*Decimal(str(x))).quantize(Decimal('0.0001'),rounding=ROUND_DOWN)) for x in (0.90,0.94,0.96,0.98,1)}|{float(ref)}|{x for x in (0.045,0.048,0.05) if float(band)*0.75<=x<=float(ref)*1.10})
    stats=peak_rates(five,mid,levels)
    nowend=int(time.time()//300)*_F
    check((nowend+8*_H)//_D*_D-8*_H==mid,'跨日，请下次重新分析')
    if nowend!=end:
        end=nowend;five=candles('5m',mid-10*_D,end,_F)
        check(daily_window(five,hour,mid)==days,'历史行情已修订')
    check(end-five[-1][0]<=_D,'同期限近24小时无有效行情，暂停')
    # 盘口 P3 看宽度、P0 看精细档。仅计算同期限可见供给，不标作真实排队名次。
    books={}
    for precision in ('P3','P0'):
        b=public(f'book/{SYMBOL}/{precision}?len=250')
        asks=sorted((pct(r),num(amt)) for r,p,n,amt in b if p==PERIOD and amt>0)
        bids=[pct(r) for r,p,n,amt in b if p==PERIOD and amt<0]
        books[precision]={'asks_n':len(asks),'best_bid':max(bids,default=None),'best_ask':asks[0][0] if asks else None,
              'last_visible_ask':asks[-1][0] if asks else None,
              'visible_supply_below_usd':{str(x):round(sum(amt for rate,amt in asks if rate<x),2) if asks and x<=asks[-1][0] else None for x in levels},
              'large_nearby':sorted([[r,round(v,2)] for r,v in asks if float(lo)*.8<=r<=float(ref)*1.1],key=lambda a:-a[1])[:8]}
    check(books['P3']['asks_n'] or books['P0']['asks_n'],'未获得同期限供给盘口')
    frr=pct(public('ticker/'+SYMBOL)[0]);check(0<frr<100,'FRR 无效')
    prior=[z for z in five if z[0]<mid];focus=round(float(band)*0.96,4)
    for k,obj in stats.items():
        x=float(k);hit=[t for t in prior if pct(t[3])>=x]
        obj.update(bars5m=len(hit),blocks6h=len({(t[0]+8*_H)//(6*_H) for t in hit}),days30=sum(d['high']>=x for d in days))
    check(len(set(levels))>=3,'档位不足')
    return {'symbol':SYMBOL,'period_days':PERIOD,'time_cst':when(end,'%Y-%m-%d %H:%M'), 'frr_pct_day':frr,
        'limits_pct_day':[float(lo),float(hi)],'reference_8of10':float(ref),'recent_band_low':float(band),
        'days10':days[-10:],'highs30':[d['high'] for d in days], 'volume10_usd':round(sum(z[5] for z in prior),2),
        'tiers_gte_10d':stats,'short_term_threshold':focus,'today':_recent(five,mid,focus),
        'last24h':_recent(five,end-24*_H,focus),'last6h':_recent(five,end-6*_H,focus),'visible_book':books}


# @local 只允许预先固定的网关；公开源码不含部署地址。
_LOCAL_BASE_SHA256='e40174888fd6d269711fb00f6d06d957d6cd90dcdf0efc392db88ab74967b93e'
_KEYFILE=(Path('/ql/data/.bfx-lending-private/client.secret') if Path('/ql/data/config').is_dir() else _ROOT/'client.secret')
_EFFORTS={'none','minimal','low','medium','high','xhigh','max'}


def llm_config():
    base=os.environ.get('BFX_AI_BASE_URL','').strip().rstrip('/')
    url=urlsplit(base)
    check(url.scheme=='https' and url.hostname and not url.query and not url.fragment and not url.username
          and not url.password and not any(ch.isspace() for ch in base) and '\\' not in base,'AI Base URL 必须是 HTTPS API 根地址，如 https://域名/v1')
    model=os.environ.get('BFX_AI_MODEL','').strip()
    effort=os.environ.get('BFX_AI_REASONING_EFFORT','high').strip().lower()
    check(re.fullmatch(r'[A-Za-z0-9_.:/-]{1,120}',model),'填写 BFX_AI_MODEL，思考等级另填，不加括号')
    check(effort in _EFFORTS,'思考等级应为 none/minimal/low/medium/high/xhigh/max')
    key=os.environ.get('BFX_AI_API_KEY','').strip()
    if key=='@local':
        check(hashlib.sha256(base.encode('utf-8')).hexdigest()==_LOCAL_BASE_SHA256,'@local 仅限已配置网关；更换接口请另填对应 AI Key')
        check(_KEYFILE.is_file() and not _KEYFILE.is_symlink() and _KEYFILE.stat().st_mode & 0o077==0,'本地 AI 客户端密钥未就绪')
        key=_KEYFILE.read_text().strip()
    check(key.isascii() and 8<=len(key)<=4096 and all(32<ord(ch)<127 for ch in key) and key not in (API_KEY, API_SECRET),'AI Key 缺失或与交易密钥混用')
    return base,model,effort,key


_INSTRUCTIONS="""你是 Bitfinex fUSD 出借报价分析员。所有利率都是每日百分数（0.0480 表示日息 0.048%，不是小数或年化）。
只根据传入数据为指定期限的固定 LIMIT 提供一条建议。以扣费后资金利用率为目标，接受等待全天高峰；不要只求秒成交、不要保证成交。
以北京时间最近10个完整自然日为主。tiers_gte_10d 是按同期限逐笔累计的各档及以上成交额，share_pct 是金额占比，绝非成交率；档位不可相加。
结合自然日覆盖、四个6小时时段（0/6/12/18时起）、高息持续性、峰值成交和30天背景判断。5分钟整根量不是高息成交量。个别两天低息不应压低主报价，防止极端插针误导。
考虑今日与过去24h的高峰、FRR、可见同期限挂单深度及等待时间。近6h低谷只能作辅助，不能单独据此降息。日内可以有多个高峰。盘口截断不表示真实队列。空缺不可视作零利率。
优先比较0.048%等多个候选档，不把 0.048% 当固定目标。仅在 limits_pct_day 区间内选最终挂单日利率，挂单价要明显低于反复出现的高位、不贴着高位挂（用户认为贴着高位基本排不到；例如反复高位 0.050% 时倾向 0.048% 左右，即让利约4%或更多，具体幅度你自己判断）；脚本不会二次让利。考虑是否值得失去原排队位置，不因小幅波动频繁换单。数据不足可 HOLD。
仅输出一个 JSON 对象，恰好三个字段：action, daily_rate_pct, reason。无在挂单时只能 PLACE 或 HOLD；有单时只能 KEEP、REPRICE 或 HOLD；PLACE/REPRICE 的 daily_rate_pct 是最多四位小数的数值；KEEP/HOLD 必须为 null。reason 为简洁中文单行依据，120字内。不输出工具调用和额外文本。"""


def _unique(pairs):
    out={}
    for k,v in pairs:
        check(k not in out,'AI 返回重复字段');out[k]=v
    return out


def _ai_floor():
    """青龙设置的日利率百分数，仅对 AI 分支生效；不把错误配置当成零。"""
    value=(_AI_FIXED_RAW or '').strip()
    check(re.fullmatch(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)',value) and len(value)<=32,
          'AI 保底 BFX_FIXED_RATE 缺失或格式错误，请填写日利率数字，不带 %')
    floor=Decimal(value)
    check(0<floor<=_HI and floor==floor.quantize(Decimal('.0001')),
          'AI 保底 BFX_FIXED_RATE 须为正数、最多四位小数且不超过 0.1000%/天')
    return floor


def _ai_quote(raw,mkt):
    """模型按市场区间选价；低于用户保底时只允许换成用户指定价，不放宽其他报价。"""
    floor=_ai_floor()
    lo,hi=[Decimal(str(v)) for v in mkt['limits_pct_day']]
    check(_LO<=lo<=hi<=_HI,'行情报价区间异常')
    check(isinstance(raw,Decimal) and raw.is_finite() and 0<raw<=_HI
          and raw==raw.quantize(Decimal('.0001')),'AI 报价单位、精度或范围错误')
    target=max(raw,floor)
    # 人工保底价独立于模型选价区间，仍不得突破全局硬限。异常高报价不降级执行。
    check(_LO<=target<=_HI and (lo<=raw<=hi or (raw<=floor and raw<=hi)),
          'AI 报价越界，或保底价低于全局硬下限，停止执行')
    return target


def parse_decision(text,mkt,current):
    check(isinstance(text,str) and 0<len(text)<1800,'AI 输出为空或过长')
    try:obj=json.loads(text,object_pairs_hook=_unique,parse_float=Decimal,parse_int=Decimal)
    except (ValueError,OverflowError,InvalidOperation):raise StopAI('AI 未返回合法 JSON') from None
    check(type(obj) is dict and set(obj)=={'action','daily_rate_pct','reason'},'AI 字段不符合约定')
    act,x,reason=obj['action'],obj['daily_rate_pct'],obj['reason']
    check(isinstance(act,str) and act in (('KEEP','HOLD','REPRICE') if current else ('HOLD','PLACE')),'AI 建议与挂单状态冲突')
    check(isinstance(reason,str) and 0<len(reason.strip())<=240 and all(ch.isprintable() for ch in reason)
          and '://' not in reason and not re.search(r'[A-Za-z0-9_-]{28,}',reason),'AI 理由格式异常')
    if act in ('KEEP','HOLD'):
        check(x is None,'不操作时日利率必须为空')
    else:
        _ai_quote(x,mkt)  # 此处只校验，保留原始报价用于通知和核对。
    return act,x,reason.strip()


def ask_ai(cfg,mkt,current):
    base,model,effort,key=cfg
    # 只发公开行情和匿名挂单利率/时长，不发用户标识、单号、资金、账户或交易密钥。
    question=json.dumps({'market':mkt,'existing_offer':current},ensure_ascii=False,allow_nan=False,separators=(',',':'))
    request={'model':model,'reasoning':{'effort':effort},'instructions':_INSTRUCTIONS,'input':question,'stream':False,'store':False}
    with requests.Session() as session:
        session.trust_env=False
        resp=session.post(base+'/responses',headers={'Authorization':'Bearer '+key},json=request,timeout=(7,240),allow_redirects=False)
        check(resp.status_code==200,f'AI 接口 HTTP {resp.status_code}，未降级或执行')
        data=resp.json()
    check(isinstance(data,dict) and data.get('status')=='completed' and not data.get('error'),'模型响应未完整完成')
    check(data.get('model')==model and isinstance(data.get('reasoning'),dict)
          and data['reasoning'].get('effort')==effort,'响应无法确认所选模型或思考等级，不执行')
    blocks=[q for q in data['output'] if q.get('type')!='reasoning']
    check(len(blocks)==1 and blocks[0].get('type')=='message' and blocks[0].get('role')=='assistant','模型响应类型不符')
    parts=blocks[0]['content'];check(len(parts)==1 and parts[0].get('type')=='output_text','模型没有返回单一文本')
    answer=parts[0]['text']
    check(isinstance(answer,str) and not any(x and x in answer for x in (key,API_KEY,API_SECRET)), '模型返回不安全内容')
    return parse_decision(answer,mkt,current)


def _offer_snapshot(offers):
    check(isinstance(offers,list) and len(offers)<=1,'检测到多笔挂单或状态不明，不操作')
    if not offers:return None
    o=offers[0]
    check(isinstance(o,list) and len(o)>=20 and type(o[0]) is int and o[0]>0 and o[1]==SYMBOL
          and type(o[2]) is int and 0<o[2]<=int(time.time()*1000)+5000 and num(o[4])>0 and o[4]==o[5]
          and o[6]=='LIMIT' and o[9] in (0,None) and o[10]=='ACTIVE' and o[15]==PERIOD
          and not o[17] and not o[19] and 0<num(o[14])<1,'非同期限普通完整出借 LIMIT，保留原单')
    return {'rate_pct_day':pct(o[14]),'age_hours':round(max(0,time.time()-o[2]/1000)/3600,2)}


def _execution_allowed():
    check(MODE=='2' and not PREVIEW and not DRY_RUN and os.environ.get('BFX_AI_MODE','').strip()=='2',
          '未明确授权当前执行模式，已禁止写入')
    check(bool(API_KEY and API_SECRET),'Bitfinex 密钥不完整')
    check(_AI_FIXED_RAW==os.environ.get('BFX_FIXED_RATE'),'AI 保底配置在运行中改变，停止执行')
    _ai_floor()
    # 青龙运行中途改成仅分析/关闭，签名前也停手；面板与当前进程的设置必须一致。
    path=Path('/ql/shell/preload/env.sh')
    if path.is_file():
        import shlex
        wanted=('BFX_AI_MODE','BFX_AI_MODEL','BFX_AI_REASONING_EFFORT','BFX_AI_BASE_URL','BFX_AI_API_KEY','BFX_FIXED_RATE')+_CASH_NAMES
        snapshot={}
        for line in path.read_text().splitlines():
            if any(line.startswith('export '+k+'=') for k in wanted):
                k,val=shlex.split(line)[1].split('=',1)
                check(k not in snapshot,'青龙存在重复设置，停止')
                snapshot[k]=val
        check(snapshot.get('BFX_AI_MODE')=='2' and all(snapshot.get(k)==os.environ.get(k) for k in wanted),'青龙设置已变化，等下一轮')


def _balance():
    x=get_explicit_funding_available_balance('USD')
    check(x is not None and x.is_finite() and x>=0 and math.isfinite(RESERVE_AMOUNT) and RESERVE_AMOUNT>=0,'没有明确可用余额或预留无效')
    return x-Decimal(str(RESERVE_AMOUNT))


def _small_cash_amount(before,has_offer):
    """只使用 Funding 明确可用额减预留，不把挂单、已借出资金或现货余额当成零钱。"""
    if not TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE:return None
    check(isinstance(before,Decimal) and before.is_finite(),'可用余额无效，禁止划转')
    threshold=Decimal(str(REORDER_AMOUNT_THRESHOLD))
    check(threshold.is_finite() and threshold>=0,'金额阈值无效，禁止划转')
    if not _CASH_MIN<=before<threshold:return None
    if not has_offer and before>=Decimal(str(MIN_OFFER_AMOUNT)):return None
    return format_transfer_amount(before)


def _cash_guard():
    # 此校验独立于 AI 给出的任何信息。模式、开关、预留、阈值或标的变化时禁止签名。
    check(MODE=='2' and not _AI_PHASE and not DRY_RUN and not PREVIEW and SYMBOL=='fUSD',
          '当前阶段禁止资金管理')
    _execution_allowed()
    check(_CASH_CONFIG=={k:os.environ.get(k) for k in _CASH_NAMES},'资金设置已变化，等下一轮')
    check(TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE and
          (_CASH_CONFIG['BFX_TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE'] or '').strip().lower()=='true',
          '未开启小额划转')
    check(DCA_ENABLED==((_CASH_CONFIG['BFX_DCA_ENABLED'] or '').strip().lower()=='true') and
          DCA_SYMBOL==(_CASH_CONFIG['BFX_DCA_SYMBOL'] or '').strip().upper(),'定投设置不一致')
    check(math.isfinite(RESERVE_AMOUNT) and RESERVE_AMOUNT>=0 and
          Decimal(str(RESERVE_AMOUNT))==Decimal(_CASH_CONFIG['BFX_RESERVE'] or '0') and
          Decimal(str(REORDER_AMOUNT_THRESHOLD))==Decimal(_CASH_CONFIG['BFX_REORDER_AMOUNT_THRESHOLD'] or '1'),
          '预留或金额阈值不一致')


def _settle_small_balance(snapshot,before):
    """只在调度锁内由本地代码调用。传入交易所快照，不接收模型的报价、理由、金额或币种。"""
    if MODE!='2' or PREVIEW or DRY_RUN or _AI_PHASE or not TRANSFER_SMALL_UNCOMMITTED_TO_EXCHANGE:return
    current=_offer_snapshot(snapshot)
    amount=_small_cash_amount(before,current is not None)
    if amount is None:
        if before>0:
            if before<_CASH_MIN:log('[划转] 不足 0.01 USD 的零头留在放贷钱包')
            else:log('[划转] 不符合小额划转条件，资金留在放贷钱包')
        return
    _cash_guard()
    check(get_active_offers(SYMBOL)==snapshot and _balance()==before,
          '小额划转前挂单或可用余额已变化，保留资金等下一轮')
    # 仅本次核实的请求可以签一次。AI 的通用签名器和 _ai_post 仍拒绝这两个端点。
    phase='transfer'
    def sign_once(path,raw,price=None):
        nonlocal phase
        _cash_guard()
        check(_small_cash_amount(before,current is not None)==amount,'划转额度检查失败')
        if phase=='transfer':
            expected={'from':'funding','to':'exchange','currency':'USD','amount':format(amount,'f')}
            check(path=='/v2/auth/w/transfer' and price is None and raw==json.dumps(expected),
                  '只允许本次指定金额从 Funding 转入现货')
        elif phase=='buy':
            check(DCA_ENABLED and re.fullmatch(r'[A-Z0-9]{2,10}',DCA_SYMBOL) and DCA_SYMBOL!='USD' and
                  isinstance(price,Decimal) and price.is_finite() and price>0,'定投标的或价格无效')
            qty=format_transfer_amount(amount*Decimal('0.995')/price)
            expected={'type':'EXCHANGE MARKET','symbol':'t'+DCA_SYMBOL+'USD','amount':format(qty,'f')}
            check(path=='/v2/auth/w/order/submit' and qty>0 and raw==json.dumps(expected),
                  '定投必须按本次已确认划转金额和指定币种计算')
        else:
            raise StopAI('禁止重复提交资金请求')
        phase='used'
        return _sign_checked_request(path,raw)

    try:
        try:
            transfer_funding_to_exchange('USD',amount,_local_sign=sign_once)
        except StopAI:raise
        except Exception:
            raise StopAI('小额划转未确认，请核对钱包；不定投、不重试') from None
        check(phase=='used','未确认划转流程，禁止定投')
        if not DCA_ENABLED:return
        if not re.fullmatch(r'[A-Z0-9]{2,10}',DCA_SYMBOL) or DCA_SYMBOL=='USD':
            log('[定投跳过] 未配置有效的定投币种，已划转金额留在现货');return
        # 原划转函数已经核对 SUCCESS、来源、去向、币种和实际金额；仅此后开放一次买入。
        _cash_guard()
        phase='buy'
        try:dca_market_buy(DCA_SYMBOL,amount,_local_sign=sign_once)
        except StopAI:raise
        except Exception:raise StopAI('划转已确认，定投结果未确认，请核对现货订单，不重试') from None
    finally:
        phase='closed'


def _ai_post(path,body):
    _execution_allowed()
    check(path in ('/v2/auth/w/funding/offer/submit','/v2/auth/w/funding/offer/cancel'),'不允许的写操作')
    raw=json.dumps(body,separators=(',',':'))
    headers=bfx_auth_headers_for_json(path,raw)
    # 写请求不跟随重定向，禁止盲重试；超时下次先重新读取挂单。
    res=requests.post(API_BASE+path,headers=headers,data=raw,timeout=(5,15),allow_redirects=False)
    check(res.status_code==200,'交易所未确认操作，等待核实')
    note=res.json()
    if isinstance(note,list) and len(note)==1 and isinstance(note[0],list):note=note[0]
    check(isinstance(note,list) and len(note)>=7 and note[6]=='SUCCESS','交易所未确认成功，停止本轮')
    item=note[4]
    if isinstance(item,list) and len(item)==1 and isinstance(item[0],list):item=item[0]
    check(isinstance(item,list) and len(item)>1 and item[1]==SYMBOL and type(item[0]) is int and item[0]>0,
          '回执缺少有效单号，停止并核对')
    return item


def _body(amount,rate):
    check(isinstance(amount,Decimal) and amount.is_finite() and amount>=Decimal(str(MIN_OFFER_AMOUNT))
          and type(PERIOD) is int and 2<=PERIOD<=120 and SYMBOL=='fUSD','金额、币种或期限不符')
    check(isinstance(rate,Decimal) and rate.is_finite() and max(_LO,_ai_floor())<=rate<=_HI and rate==rate.quantize(Decimal('.0001')),'执行价低于保底或不合规')
    return {'type':'LIMIT','symbol':SYMBOL,'period':PERIOD,'amount':format(format_transfer_amount(amount),'f'),
            'rate':format(rate/100,'.10f'),'flags':0}


def _placed_by_ai(offer_id):
    try:return json.loads((_ROOT/'last-ai-offer.json').read_text()).get('id')==offer_id
    except (OSError,ValueError,AttributeError):return False


def apply_ai(act,rate,snapshot,before,mkt,deadline):
    _execution_allowed()
    current=_offer_snapshot(snapshot)
    check(math.isfinite(REORDER_AMOUNT_THRESHOLD) and REORDER_AMOUNT_THRESHOLD>=0,'重挂金额阈值无效')
    # 与原脚本一致：可放贷金额变化超过阈值时并入现有挂单，不受 24 小时保留规则限制。
    resize=current is not None and abs(before)>Decimal(str(REORDER_AMOUNT_THRESHOLD))
    if act=='HOLD':
        log('[执行] 暂停本轮操作，保留现状');return
    if act=='KEEP' and not resize:
        log('[执行] 保留现有挂单')
        if current:return 'unchanged'
        return
    if act=='KEEP':
        original=(Decimal(str(snapshot[0][14]))*100).quantize(Decimal('.0001'),rounding=ROUND_DOWN)
        rate=max(original,_ai_floor())
        log(f'[执行] 回款合并，原价 {original:.4f}%/天，保底后按 {rate:.4f}%/天重挂')
    else:
        check((act=='PLACE' and current is None) or (act=='REPRICE' and current is not None),'动作不匹配')
        rate=_ai_quote(rate,mkt)  # 先保底，再判断排队保护、利差和撤单条件。
    total=before
    if current:
        row=snapshot[0];total+=Decimal(str(row[4]))
        if not resize:
            # 24 小时保护只针对 AI 自己挂的单；原策略或手动挂的单可立即接管。
            if _placed_by_ai(row[0]) and time.time()-row[2]/1000<24*3600:
                log('[执行] AI 挂单尚未满 24 小时，保留排队位置');return 'unchanged'
            gap=abs(Decimal(str(row[14]))*100-rate)
            if gap<=Decimal(str(FRR_CHANGE_THRESHOLD)):
                log(f'[执行] 保底后与在挂单相差 {gap:.8f} 个百分点，未超过 {FRR_CHANGE_THRESHOLD}，保留排队位置');return 'unchanged'
    if total<Decimal(str(MIN_OFFER_AMOUNT)):
        log('[执行] 扣除预留后金额不足，不撤单、不转账');return
    _body(total,rate)
    check(get_active_offers(SYMBOL)==snapshot and _balance()==before,'分析期间挂单或余额变化，下轮核对')
    check(time.monotonic()<deadline,'报价过期')
    if current:
        log('[执行] 撤换当前这一笔挂单')
        result=_ai_post('/v2/auth/w/funding/offer/cancel',{'id':snapshot[0][0]})
        check(result[0]==snapshot[0][0],'撤单回执与原单不一致，不重挂')
        time.sleep(5)
    check(get_active_offers(SYMBOL)==[],'检测到未完成或新增挂单，停止')
    free=_balance()
    check(free>=total-Decimal('0.01'),'撤单后资金尚未到账，下轮再挂')
    payload=_body(min(free,total),rate)
    check(time.monotonic()<deadline,'报价过期，停止提交')
    log(f"[执行] 提交固定 LIMIT {rate:.4f}%/天，{PERIOD} 天，{Decimal(payload['amount']):.2f} USD")
    result=_ai_post('/v2/auth/w/funding/offer/submit',payload)
    check(len(result)>=16 and result[6]=='LIMIT' and result[15]==PERIOD
          and format(Decimal(str(result[14])),'.10f')==payload['rate'],'提交后回执字段待确认，勿重复提交')
    atomic_state(_ROOT/'last-ai-offer.json',{'id':result[0]})
    log('[执行] 交易所已确认提交；不代表已成交')


def llm_run():
    readonly=PREVIEW or MODE=='1'
    label='仅分析' if readonly else '执行模式'
    if not readonly:_execution_allowed()
    floor=_ai_floor()
    cfg=llm_config();log(f'Bitfinex AI V2.2 · {label} | {SYMBOL} {PERIOD} 天 | {cfg[1]} / {cfg[2]}')
    log(f'[保底] BFX_FIXED_RATE = {floor:.4f}%/天，仅适用于 AI 报价，不单独触发撤单')
    snapshot=[];before=None;current=None
    # --preview 与仅分析完全不要求交易私钥。正常分析若配置了私钥，只读单笔当前报价/等待时长。
    if not readonly:
        # 没有挂单也没有可挂资金时，不采集行情、不调用模型。
        try:
            initial=get_active_offers(SYMBOL)
            no_offer=_offer_snapshot(initial) is None
            net=_balance() if no_offer else None
            empty=no_offer and net<Decimal(str(MIN_OFFER_AMOUNT))
        except StopAI:
            raise
        except Exception:
            raise StopAI('挂单或可用金额无法确认，本轮不交易') from None
        if empty:
            log('[跳过] 没有挂单，可放贷金额低于最低限额，本轮不调用 AI')
            _settle_small_balance(initial,net)
            return
    data=market(); deadline=time.monotonic()+300
    if 'frr_pct_day' in data:
        try:log(_notice_frr(data['frr_pct_day']))
        except (InvalidOperation,ValueError):pass
    if not PREVIEW and API_KEY and API_SECRET:
        try:
            snapshot=get_active_offers(SYMBOL);current=_offer_snapshot(snapshot)
            if not readonly:before=_balance()
        except Exception:
            if not readonly:raise StopAI('挂单或可用金额无法确认，本轮不交易') from None
            snapshot=[];current=None;log('[提示] 无法确认单笔挂单，仅给出新资金的市场报价')
    if current:log(f"[已有] {current['rate_pct_day']:.6f}%/天 | 等待 {current['age_hours']:.2f} 小时 | {snapshot[0][4]:.2f} USD")
    log(f"[行情] 北京时间 {data['time_cst']} | 10 个完整自然日 | 8/10 参考 {data['reference_8of10']:.6f}%/天")
    for k,info in data['tiers_gte_10d'].items():
        log(f"≥{k}%：{info['days']}/10 天，{info['blocks6h']}/40 时段，成交额占比 {info['share_pct']:.2f}%，近30天 {info['days30']} 天")
    log(f"[日内] ≥{data['short_term_threshold']}% 5分钟线：今天 {data['today']['high_5m_count']} 根，24h {data['last24h']['high_5m_count']} 根，6h {data['last6h']['high_5m_count']} 根")
    started=time.monotonic()
    act,rate,reason=ask_ai(cfg,data,current)
    log(f'[AI] 模型耗时 {time.monotonic()-started:.0f} 秒')
    check(time.monotonic()<deadline and data['time_cst'][:10]==when(int(time.time()*1000),'%Y-%m-%d'), 'LLM 耗时过长或跨日，忽略报价')
    log(f'[AI] {act} | {reason}')
    if rate is not None:
        target=_ai_quote(rate,data)
        if target!=rate:
            log(f'[保底] AI 原报价 {rate:.4f}%/天低于保护值，改用 {target:.4f}%/天')
        log(f'[建议] LIMIT {target:.4f}%/天 | 税费前单利年化 {target*365:.2f}% | 并非成交承诺')
    elif current and Decimal(str(current['rate_pct_day']))<floor:
        log('[提示] 现有挂单低于保底，无新报价时不主动撤单；如有回款触发合并，重挂仍须保底')
    if readonly:
        log('[仅预览] 未访问账户，未做任何操作' if PREVIEW else '[仅分析] 以上 AI 建议不执行，原策略照常运行');return
    outcome=apply_ai(act,rate,snapshot,before,data,deadline)
    if outcome=='unchanged':
        _settle_small_balance(snapshot,before)


def dispatch():
    if not PREVIEW and str(Path(__file__).resolve()).startswith('/ql/data/scripts/') and Path('/ql/shell/preload/env.sh').is_file():
        # 青龙保存变量时会同时生成 Python 和 shell 两套导出。不同步时禁止落到旧实盘路径。
        import shlex
        found=[shlex.split(line)[1].partition('=')[2].strip() for line in Path('/ql/shell/preload/env.sh').read_text().splitlines() if line.startswith('export BFX_AI_MODE=')]
        if (found and found!=[MODE]) or (not found and MODE!='0'):
            raise SystemExit('青龙模式导出不一致，停止执行')
    if MODE!='2' and not PREVIEW:
        # 模式 0/1：原版定价、挂单、划转、定投照常执行。
        main()
        if MODE=='0':return
        # 模式 1：原策略跑完后另发一条 AI 建议，本阶段禁止写请求。
        global _AI_PHASE
        _AI_PHASE=True;_notify_lines.clear()
    if PREVIEW and MODE=='0':
        frr=get_frr(SYMBOL) if USE_FRR else 0
        kind,rate,desc=calc_target_rate(USE_FRR,FRR_OFFSET,FIXED_RATE,frr)
        print(f'[仅预览] 原策略 {desc} {kind} rate={rate:.10f}');return
    status='✅';ok=True
    try:
        _ROOT.mkdir(exist_ok=True,mode=0o700,parents=True)
        with (_ROOT/'run.lock').open('a') as f:
            try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise StopAI('已有分析任务运行，拒绝重入') from None
            llm_run()
    except StopAI as e:
        ok=False;status='⚠️';log(f'[停止] {e}')
    except Exception as e:
        ok=False;status='⚠️';log(f'[停止] {type(e).__name__}：不重试资金操作；若已尝试写入请核对交易所回执')
    if not PREVIEW:send_ql_notify('Bitfinex AI '+('仅分析 ' if MODE=='1' else '执行 ')+status)
    if not ok:raise SystemExit(1)


if __name__=='__main__':
    if sys.argv[1:] not in ([],['--preview']):raise SystemExit('参数无效，停止。预览用 --preview')
    dispatch()
