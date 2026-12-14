"""Screenshot regressions: the final row, corner stones and labels must fit."""
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from PIL import Image

from llmboard.game import Game
from llmboard import shot


class ShotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_png_vertical_grid_reaches_the_last_row(self):
        for size in (9, 13, 19):
            with self.subTest(size=size):
                path = shot.render(Game(size).state_dict(), self.root)
                with Image.open(path) as img:
                    # Derive the final intersection from the image margins,
                    # then sample the vertical segment just above it.
                    bottom = img.height - 46
                    for x in (46, img.width-46):
                        self.assertEqual(img.getpixel((x, bottom-10)), shot.LINE)

    def test_png_bottom_background_and_corner_stones_are_complete(self):
        for size in (9, 13, 19):
            with self.subTest(size=size):
                game = Game(size)
                last = shot.LETTERS[size-1]
                game.play("A1", "b"); game.play(last+"1", "w")
                path = shot.render(game.state_dict(), self.root)
                with Image.open(path) as img:
                    bottom = img.height-46
                    self.assertEqual(img.getpixel((46, bottom+14)), shot.BLACK)
                    self.assertEqual(img.getpixel((img.width-46, bottom+14)), shot.WHITE)
                    self.assertEqual(img.getpixel((img.width//2+12, bottom+10)), shot.WOOD)
                    # No coordinate glyph may touch the right image edge.
                    self.assertTrue(all(img.getpixel((img.width-1,y)) == shot.BG for y in range(42,img.height)))

    def svg(self, game):
        path = shot.render(game.state_dict(), self.root, force_svg=True)
        return ET.parse(path).getroot()

    def test_svg_grid_is_square_and_inside_the_wood_and_canvas(self):
        ns = {"s":"http://www.w3.org/2000/svg"}
        for size in (9, 13, 19):
            with self.subTest(size=size):
                root = self.svg(Game(size))
                width,height = float(root.get("width")),float(root.get("height"))
                self.assertGreater(height,width)  # Includes the title above the square board.
                lines=root.findall("s:line",ns)
                vertical=[n for n in lines if n.get("x1")==n.get("x2")]
                horizontal=[n for n in lines if n.get("y1")==n.get("y2")]
                self.assertEqual(len(vertical),size); self.assertEqual(len(horizontal),size)
                bottom=max(float(n.get("y1")) for n in horizontal)
                self.assertTrue(all(float(n.get("y2"))==bottom for n in vertical))
                span_x=float(horizontal[0].get("x2"))-float(horizontal[0].get("x1"))
                span_y=float(vertical[0].get("y2"))-float(vertical[0].get("y1"))
                self.assertEqual(span_x,span_y)
                wood=root.findall("s:rect",ns)[2]
                self.assertEqual(float(wood.get("width")),float(wood.get("height")))
                self.assertGreater(float(wood.get("y"))+float(wood.get("height")),bottom+16)
                self.assertLess(bottom+18,height)

    def test_svg_corner_stones_and_labels_fit_and_columns_do_not_cover_title(self):
        ns={"s":"http://www.w3.org/2000/svg"}
        for size in (9,13,19):
            with self.subTest(size=size):
                game=Game(size);last=shot.LETTERS[size-1]
                for coord,color in (("A1","b"),(last+"1","w"),("A"+str(size),"b"),(last+str(size),"w")):
                    game.play(coord,color)
                root=self.svg(game);width,height=float(root.get("width")),float(root.get("height"))
                for node in root.findall("s:circle",ns):
                    x,y,r=map(float,(node.get("cx"),node.get("cy"),node.get("r")))
                    self.assertTrue(0<x-r<x+r<width)
                    self.assertTrue(0<y-r<y+r<height)
                for node in root.findall("s:text",ns)[1:]:
                    x,y=float(node.get("x")),float(node.get("y"))
                    self.assertEqual(node.get("text-anchor"),"middle")
                    self.assertTrue(8<x<width-8)
                    self.assertTrue(42<y<height-8)

    def test_svg_player_names_are_escaped_as_text(self):
        game=Game();game.set_info(PB="A&B <black>",PW="white > black")
        root=self.svg(game)
        title=root.find("{http://www.w3.org/2000/svg}text")
        self.assertIn("A&B <black>",title.text)

    def test_both_formats_leave_state_unchanged_and_keep_a_full_copy(self):
        game=Game();game.play("T1")
        state=game.state_dict();before=json.dumps(state,sort_keys=True)
        path=shot.render(state,self.root,keep=True)
        self.assertEqual(Path(path).read_bytes(),(self.root/"shots"/"第001手.png").read_bytes())
        shot.render(state,self.root,force_svg=True)
        self.assertEqual(json.dumps(state,sort_keys=True),before)


if __name__=="__main__":unittest.main()
