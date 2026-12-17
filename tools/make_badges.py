"""Generate original text badges locally. Requires Pillow and a font with Czech glyphs."""
from argparse import ArgumentParser
from pathlib import Path

def make(directory,font_path):
    from PIL import Image,ImageDraw,ImageFont
    directory.mkdir(parents=True,exist_ok=True)
    font=ImageFont.truetype(str(font_path),52)
    for tenths in range(1001):
        percent=str(tenths//10) if not tenths%10 else f'{tenths//10},{tenths%10}'
        canvas=Image.new('RGBA',(448,100))
        draw=ImageDraw.Draw(canvas)
        draw.rounded_rectangle((2,2,445,97),radius=18,fill=(17,13,19,255),outline=(226,221,232,255),width=4)
        draw.rounded_rectangle((24,23,36,77),radius=6,fill=(232,82,66,255))
        draw.text((53,50),f'ČSFD {percent} %',font=font,fill='white',anchor='lm')
        canvas.save(directory/f'{tenths}.png')

if __name__=='__main__':
    args=ArgumentParser(description=__doc__)
    args.add_argument('directory',type=Path)
    args.add_argument('--font',type=Path,default=Path('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'))
    values=args.parse_args()
    make(values.directory,values.font)
