import unittest

from greet.app import greet, render_home


class HomePageTest(unittest.TestCase):
    def test_heading(self):
        self.assertIn("<h1>Hello, world</h1>", render_home())


class GreetTest(unittest.TestCase):
    def test_greeting(self):
        self.assertEqual(greet("Ana"), {"greeting": "Hello, Ana"})
