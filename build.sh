#!/usr/bin/env bash
# 打 Lambda zip 包：Linux x86_64 / Python 3.12 的依赖 + 两个源文件，输出 build/lambda.zip
# Playwright 的 node 驱动要 libatomic.so.1，Lambda 的 Amazon Linux 2023 运行环境里没有，
# 所以从 AL2023 官方仓库下载，核对 sha256 后放进 lib/（Lambda 默认会在 /var/task/lib 里找共享库）。
set -euo pipefail
cd "$(dirname "$0")"
rm -rf build && mkdir -p build/pkg/lib build/dl
python3 -m pip install -q --disable-pip-version-check --platform manylinux2014_x86_64 --implementation cp \
  --python-version 3.12 --only-binary=:all: --target build/pkg -r requirements.txt
cp handler.py support_page.py build/pkg/

MIRROR=$(curl -fsS https://cdn.amazonlinux.com/al2023/core/mirrors/latest/x86_64/mirror.list | head -1)
MIRROR=${MIRROR%/}
curl -fsS "$MIRROR/repodata/repomd.xml" -o build/dl/repomd.xml
PRIMARY=$(python3 -I -c 'import re,sys;s=open(sys.argv[1]).read();print(re.search(r"<data type=\"primary\">.*?<location href=\"([^\"]+)\"",s,re.S).group(1))' build/dl/repomd.xml)
curl -fsS "$MIRROR/$PRIMARY" -o build/dl/primary.gz
read -r LOC SHA < <(python3 -I -c '
import gzip,re,sys
s=gzip.open(sys.argv[1]).read().decode()
pk=[m for m in re.findall(r"<package type=\"rpm\">.*?</package>",s,re.S) if "<name>libatomic</name>" in m and "<arch>x86_64</arch>" in m]
m=pk[-1]
print(re.search(r"<location href=\"([^\"]+)\"",m).group(1), re.search(r"<checksum type=\"sha256\" pkgid=\"YES\">([0-9a-f]+)",m).group(1))' build/dl/primary.gz)
curl -fsS "$MIRROR/$LOC" -o build/dl/libatomic.rpm
echo "$SHA  build/dl/libatomic.rpm" | shasum -a 256 -c - >/dev/null
(cd build/dl && tar -xf libatomic.rpm)
cp -P build/dl/usr/lib64/libatomic.so.1* build/pkg/lib/

find build/pkg -name "__pycache__" -type d -prune -exec rm -rf {} +
(cd build/pkg && zip -qry ../lambda.zip .)
echo "libatomic: $(basename "$LOC")  zip: $(du -h build/lambda.zip | cut -f1)  unzipped: $(du -sh build/pkg | cut -f1)"
