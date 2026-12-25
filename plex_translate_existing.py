"""Reject legacy translation plans. Scheduled runs use verified ČSFD descriptions."""

import argparse
from pathlib import Path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.parse_args()
    parser.exit(2, 'Plány automatického překladu se již nepoužívají. Popisy ověřuje běžný cyklus Plex ČSFD CZ.\n')
