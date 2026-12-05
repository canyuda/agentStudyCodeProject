"""python -m guarded_harness 的入口；命令与依赖见 cli.py 的模块说明。"""

from .cli import main

raise SystemExit(main())
