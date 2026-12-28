from pathlib import Path

from setuptools import find_packages, setup

readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")

setup(
    # Metadata
    name="hf-torrent",
    version="0.0.2",
    author="Ligeng Zhu",
    author_email="lykensyu+github@gmail.com",
    url="https://github.com/Lyken17/hf-torrent/",
    description="A tool to download HuggingFace models via BitTorrent.",
    long_description=readme,
    long_description_content_type="text/markdown",
    license="MIT",
    # Package info
    packages=find_packages(exclude=("*test*",)),
    install_requires=["aria2p[tui]", "requests"],
    extras_require={
        "creator": ["bencodepy", "huggingface_hub>=0.25", "pytz", "PyYAML"],
    },
    # Classifiers
    classifiers=[
        "Programming Language :: Python :: 3",
    ],
    entry_points={"console_scripts": ["hf-torrent=hf_torrent.main:run"]},
)
