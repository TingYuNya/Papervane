"""把圆体字库裁成只含界面文字的小文件。界面文案有增减时重新运行。

用法：python3 -I scripts/subset-font.py 寒蝉圆黑体.ttf（需要 fonttools 与 brotli）
"""

import re
import sys
from pathlib import Path

from fontTools import subset

web = Path(__file__).resolve().parent.parent
text = "".join(path.read_text("utf-8") for path in (web / "src").rglob("*.ts*"))
chars = set(re.findall(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]", text)) | set("0123456789月日")
options = subset.Options(flavor="woff2", layout_features=["*"], hinting=False)
font = subset.load_font(sys.argv[1], options)
tool = subset.Subsetter(options)
tool.populate(unicodes=[ord(char) for char in chars])
tool.subset(font)
# 原字体保留了字体名，裁剪版必须改名。
for record in font["name"].names:
    if record.nameID in (1, 3, 4, 6, 16):
        record.string = "PapervaneMaru"
target = web / "public/fonts/maru-ui.woff2"
subset.save_font(font, str(target), options)
print(f"{len(chars)} 个字，{target.stat().st_size // 1024} KB")
