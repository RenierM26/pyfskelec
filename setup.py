from pathlib import Path

import setuptools

setuptools.setup(
    name="pyfskelec",
    version="0.1.4",
    description="Unofficial client library for the ArmME / MiFalcon (pyfskelec) API.",
    long_description=Path(__file__).with_name("README.md").read_text(encoding="utf-8"),
    long_description_content_type="text/markdown",
    url="https://github.com/RenierM26/pyfskelec/",
    author="Renier Moorcroft",
    author_email="RenierM26@users.github.com",
    license="GPL-3.0 license",
    python_requires=">=3.10",
    packages=setuptools.find_packages(include=["pyfskelec", "pyfskelec.*"]),
    install_requires=["requests"],
    extras_require={
        "test": ["pytest>=8"],
        "lint": [
            "codespell",
            "mypy",
            "pip-audit",
            "pyright",
            "ruff",
            "types-requests",
            "types-setuptools",
        ],
    },
    entry_points={"console_scripts": ["pyfskelec = pyfskelec.__main__:main"]},
)
