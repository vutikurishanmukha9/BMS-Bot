import sys

from bms_bot.runtime import main, run_supervised


if __name__ == '__main__':
    if sys.argv[1:] == ['--supervise']:
        raise SystemExit(run_supervised())
    main()
