"""版本号的唯一事实源。

``pyproject.toml`` 通过 ``[tool.setuptools.dynamic] version = {attr = ...}``
在构建时读取本文件；包内其它位置一律 ``from mineru_parser._version import __version__``。
发版只改这一处。
"""

__version__ = "2.2.1"
