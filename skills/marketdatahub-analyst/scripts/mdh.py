"""MarketDataHub 本地研究台：默认只读，只有明确发布才写报告。"""

import argparse
import json
import sys

import desk
import mdh_client
import mirror
import study


def parser():
    top = argparse.ArgumentParser(description=__doc__)
    commands = top.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('configure', help='交互绑定服务地址和一次显示的研究凭据')
    setup.add_argument('origin')
    scan = commands.add_parser('scan', help='关注池强弱与资金排名')
    scan.add_argument('--sort', default='changePct', choices=('changePct','oiChange1h','net1h'))
    for name, help_text in [('analyze','分析并保留本地草稿'), ('backtest','带成本的样本外回测')]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument('symbol', type=desk.symbol)
        if name == 'analyze':
            command.add_argument('--backtest', action='store_true', help='先回测，再把同币种结果附于草稿')
            command.add_argument('--publish', action='store_true', help='立即发布本地规则草稿，不代表 Codex 解读')
        command.add_argument('--strategy', choices=('trend','reversal'))
        for key in ('days','start','end','frame','hold','fee','slippage','oos'):
            command.add_argument('--'+key)
    submit = commands.add_parser('publish', help='发布此合约的本地草稿或重试原请求')
    submit.add_argument('symbol', type=desk.symbol)
    submit.add_argument('--snapshot', help='指定原草稿 snapshotId；不指定时选最近一次')
    submit.add_argument('--notes', help='Codex 解读 JSON 路径；- 表示从标准输入读取')
    features = commands.add_parser('features', help='时点因子与多币矩阵')
    features.add_argument('symbols', nargs='+',type=desk.symbol)
    for key in ('factor','horizon','frame','days','oos','at'):
        features.add_argument('--'+key)
    for name, description in [('candles','已收盘 K 线'), ('history','相似历史'), ('quality','数据质量'),
                              ('orderflow','主动流与强平'), ('depth','盘口'), ('derivatives','持仓、费率和多空比')]:
        command = commands.add_parser(name, help=description)
        command.add_argument('symbol', type=desk.symbol)
        if name in ('candles', 'history'):
            command.add_argument('--at', help='截止 UTC 毫秒')
            if name == 'candles':
                command.add_argument('--frame')
                command.add_argument('--limit')
        else:
            command.add_argument('--hours', choices=('1','4','12','24'))
    for name, description in [('reports','报告记录'), ('review','错判和到期结果复盘'), ('evaluation','方向成绩')]:
        command = commands.add_parser(name, help=description)
        command.add_argument('symbol', nargs='?', type=desk.symbol)
        if name != 'evaluation':
            command.add_argument('--errors', action='store_const', const='1', help='仅查看已核验错判')
            command.add_argument('--id', help='单份报告含冻结的原始分析')
            command.add_argument('--limit')
            command.add_argument('--before')
    study.add_commands(commands)
    mirror.add_commands(commands)
    return top


def run(args):
    name = args.command
    if name == 'configure':
        return mdh_client.configure(args.origin)
    if name in ('offline','sync-day'):
        return mirror.run(args, None if name == 'offline' else mdh_client.load())
    if name == 'study':
        return study.run(args, None if args.replay or args.mirror else mdh_client.load())
    client = mdh_client.load()
    if name == 'scan':
        return desk.scan(client, args.sort)
    if name == 'publish':
        return desk.publish(client, args.symbol, args.snapshot, args.notes)
    params = {k:v for k,v in vars(args).items() if k != 'command' and v is not None}
    if name == 'analyze':
        params.pop('symbol')
        params.pop('publish')
        params.pop('backtest')
        if params and not args.backtest:
            raise ValueError('附加回测参数时请指定 --backtest。')
        data = desk.analyze(client, args.symbol, params if args.backtest else None)
        if args.publish:
            if not data['draft']:
                raise ValueError('快照不完整，未发布：'+'；'.join(data['evidence']['warnings']))
            data['receipt'] = desk.publish(client,args.symbol,data['snapshotId'])
        return data
    if name == 'features':
        params['symbols'] = ','.join(args.symbols)
    if name == 'review':
        if args.id:
            return client.get('reports', params)
        scope = {'symbol':args.symbol} if args.symbol else {}
        data = client.get('reports', params)
        data['evaluation'] = client.get('evaluation',scope)
        data['note'] = '成绩对应整个筛选币种范围，不限本页；用 --id 核对当时证据。'
        return data
    return client.get(name,params)


def main():
    try:
        data = run(parser().parse_args())
        print(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',',':')))
    except (KeyError, TypeError, AttributeError, RecursionError, UnicodeError, json.JSONDecodeError):
        sys.exit('输入或响应格式错误，请核对服务版本和本机文件。')
    except FileNotFoundError:
        sys.exit('找不到本地草稿、研究文件或镜像，请核对原文件或已有镜像路径。')
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))


if __name__ == '__main__':
    main()
