"""Sync only formal forecasts and their reports. Does not generate predictions."""

import argparse
import json

from storage import DATA
from analyze import normalize, store
from hub_client import sync


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('symbol', nargs='?', default='ALL')
    symbol = parser.parse_args().symbol
    directory = DATA/'klines'
    folders = ([path.parent for path in directory.glob('*USDT/predictions')] if symbol.upper() == 'ALL'
               else [directory/normalize(symbol)])
    for folder in folders:
        print(json.dumps(dict(symbol=folder.name, **sync(folder, store)), ensure_ascii=False))


if __name__ == '__main__':
    main()
