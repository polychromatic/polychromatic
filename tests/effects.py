import glob
import json
import os
import unittest

import polychromatic.common as common
import polychromatic.effects as effects
import polychromatic.locales as locales
import polychromatic.preferences as preferences


class TestEffects(unittest.TestCase):
    """
    Test the internals of Polychromatic.
    """
    @classmethod
    def setUpClass(self):
        self.i18n = locales.Locales("polychromatic")
        self._ = self.i18n.init()
        self.dbg = common.Debugging()
        self.paths = common.paths
        preferences.init(self._)

        self.fileman = effects.EffectFileManagement()

        # Dummy content
        self.fileman.save_item(self.fileman.init_data("Test 1", effects.TYPE_LAYERED))
        self.fileman.save_item(self.fileman.init_data("Test 2", effects.TYPE_LAYERED))
        self.fileman.save_item(self.fileman.init_data("Test 3", effects.TYPE_LAYERED))

        # Unit test resources
        self.res_path = os.path.join(os.path.dirname(__file__), "files")

    @classmethod
    def tearDownClass(self):
        pass

    def setUp(self):
        pass

    def tearDown(self):
        pass

    def test_create_layered_effect(self):
        data1 = self.fileman.init_data("My Layered Effect", effects.TYPE_LAYERED)
        success, path = self.fileman.save_item(data1)
        data2 = self.fileman.get_item(path)
        self.assertEqual(type(data2), dict, "Could not create a layered effect")

    def test_create_scripted_effect(self):
        data1 = self.fileman.init_data("My Scripted Effect", effects.TYPE_SCRIPTED)
        success, path = self.fileman.save_item(data1)
        data2 = self.fileman.get_item(path)
        self.assertEqual(type(data2), dict, "Could not create a scripted effect")

    def test_bundled_effects_are_valid(self):
        paths = glob.glob(os.path.join(self.paths.data_dir, "effects", "*.json"))
        self.assertTrue(paths, "No bundled effects found")
        for path in paths:
            data = self.fileman.get_item(path)
            self.assertEqual(type(data), dict, "Bundled effect is invalid: " + path)

    def test_aurora_veil(self):
        path = os.path.join(self.paths.data_dir, "effects", "aurora-veil.json")
        data = self.fileman.get_item(path)
        self.assertEqual(data["type"], effects.TYPE_SEQUENCE)
        self.assertEqual((data["map_cols"], data["map_rows"]), (18, 6))
        self.assertTrue(data["loop"])

        # Only keys the keyboard has are lit, and every frame lights all of them
        with open(os.path.join(self.paths.data_dir, "devicemaps", "huntsman_te_en_US.json")) as f:
            cells = {(str(x), str(y)) for x, y in json.load(f).values()}
        for frame in data["frames"]:
            lit = {(x, y) for x in frame for y in frame[x]}
            self.assertEqual(lit, cells)
            for x in frame:
                for colour in frame[x].values():
                    self.assertTrue(common.validate_hex(colour), colour)

        # The loop has no visible jump where it starts again
        def difference(a, b):
            total = 0
            for x in a:
                for y in a[x]:
                    total += sum(abs(int(a[x][y][i:i + 2], 16) - int(b[x][y][i:i + 2], 16)) for i in (1, 3, 5))
            return total
        frames = data["frames"]
        steps = [difference(frames[i], frames[(i + 1) % len(frames)]) for i in range(len(frames))]
        self.assertLess(steps[-1], 1.5 * sum(steps) / len(steps))

    def test_create_sequence_effect(self):
        data1 = self.fileman.init_data("My Sequence Effect", effects.TYPE_SEQUENCE)
        success, path = self.fileman.save_item(data1)
        data2 = self.fileman.get_item(path)
        self.assertEqual(type(data2), dict, "Could not create a sequence effect")

    def test_illegal_unix_filename(self):
        data = self.fileman.init_data("Game / Application & More", effects.TYPE_LAYERED)
        success, path = self.fileman.save_item(data)
        self.assertTrue(os.path.exists(path), "Failed to strip illegal Unix filename characters")

    def test_unicode_characters(self):
        data = self.fileman.init_data("Game: What? Who! Where: ƀƁƂƃƄƅƆƇƈƉƊƌƍƎƏƐƑƒ 😁", effects.TYPE_LAYERED)
        success, path = self.fileman.save_item(data)
        self.assertTrue(os.path.exists(path), "Failed to process Unicode characters")

    def _local_items(self):
        """
        The effects made by the user. The bundled ones must stay untouched.
        """
        local = os.path.realpath(self.fileman.local_path)
        return [item for item in self.fileman.get_item_list()
                if os.path.realpath(os.path.dirname(item["path"])) == local]

    def test_get_effect_list(self):
        items = self.fileman.get_item_list()
        self.assertGreaterEqual(len(items), 3, "Could not get a list of effects")

    def test_get_effect(self):
        items = self._local_items()
        data = self.fileman.get_item(items[0]["path"])
        self.assertEqual(type(data["name"]), str, "Could not get an effect")

    def test_delete_effect(self):
        items = self._local_items()
        data = self.fileman.get_item(items[0]["path"])
        path_to_delete = data["parsed"]["path"]
        self.fileman.delete_item(path_to_delete)
        self.assertEqual(os.path.exists(path_to_delete), False, "Could not delete an effect")

    def test_clone_effect(self):
        items = self._local_items()
        data = self.fileman.get_item(items[0]["path"])
        source_path = data["parsed"]["path"]
        cloned_path = self.fileman.clone_item(source_path)
        self.assertEqual(os.path.exists(source_path), os.path.exists(cloned_path), "Could not clone an effect")

    def test_rename_effect(self):
        items = self._local_items()
        data = self.fileman.get_item(items[0]["path"])
        orig_path = data["parsed"]["path"]
        data["name"] = "NEW NAME"
        self.fileman.save_item(data, orig_path)
        self.assertEqual(os.path.exists(orig_path), False, "Could not rename an effect")

    def test_saving_duplicate_name(self):
        items = self._local_items()
        data = self.fileman.get_item(items[0]["path"])
        orig_path = data["parsed"]["path"]
        success, new_path = self.fileman.save_item(data)
        self.assertNotEqual(orig_path, new_path, "Could not save an effect with a duplicate filename")

    def test_devicemap_map_json(self):
        passed = True
        with open("data/devicemaps/maps.json") as f:
            data = json.load(f)
        for name in data.keys():
            item = data[name]
            keys = list(item.keys())
            if False in [
                "filename" in keys,
                "rows" in keys,
                "cols" in keys,
                "locale" in keys,
                "scancode" in keys
            ]:
                passed = False

        self.assertEqual(passed, True, "Item(s) missing keys in maps.json")

    def test_devicemap_valid_json(self):
        passed = True
        for svg_file in glob.glob("data/devicemaps/*.json"):
            with open(svg_file) as f:
                try:
                    json.load(f)
                except Exception as e:
                    print(svg_file, str(e))
                    passed = False

        self.assertEqual(passed, True, "Invalid JSON: " + svg_file)

    def test_devicemap_map_exists(self):
        passed = True
        with open("data/devicemaps/maps.json") as f:
            data = json.load(f)
        for name in data.keys():
            if not os.path.exists("data/devicemaps/" + data[name]["filename"]):
                passed = False

        self.assertEqual(passed, True, "maps.json referenced SVG files that do not exist")

    def test_devicemap_map_xy_check(self):
        for svg_file in glob.glob("data/devicemaps/*.svg"):
            with open(svg_file) as f:
                data = " ".join(f.readlines())

                # SVGs should have at least one "LED" class.
                if data.find("LED") == -1:
                    self.assertTrue(False, "Device map {0} does not specify an LED class!".format(os.path.basename(svg_file)))
                found_an_ID = False
                for x in range(0, 50):
                    for y in range(0, 50):
                        if data.find("x{0}-y{1}".format(str(x), str(y))) != -1:
                            found_an_ID = True

                # SVGs should have at least one "x0-y0" ID.
                if not found_an_ID:
                    self.assertTrue(False, "Device map {0} does not specify IDs!".format(os.path.basename(svg_file)))

        self.assertEqual(True, True)
