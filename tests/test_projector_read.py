import os
import threading
import unittest

import projector_read as pr


class ProjectorReadTests(unittest.TestCase):
    def test_only_read_queries_pass(self):
        pr.check_queries(["*pow=?#", "*ltim=?#"])
        for bad in ("*pow=on#", "*pow=off#", "*lampm=lnor#", "*pow=?# ", "pow=?", "*pow=?#*pow=on#"):
            with self.assertRaises(SystemExit):
                pr.check_queries([bad])

    def test_main_refuses_a_write_before_opening_any_port(self):
        with self.assertRaises(SystemExit):
            pr.main(["--port", "/nonexistent", "*pow=on#"])

    def test_query_returns_the_answer_not_the_echo(self):
        master, slave = os.openpty()
        name = os.ttyname(slave)
        fd = pr.open_port(name)

        def projector():
            got = b""
            while b"#" not in got:
                got += os.read(master, 64)
            os.write(master, b">*pow=?#\r\r\n*POW=ON#\r\n")
        t = threading.Thread(target=projector)
        t.start()
        try:
            self.assertEqual(pr.query(fd, "*pow=?#"), "*POW=ON#")
        finally:
            t.join(2)
            os.close(fd)
            os.close(slave)
            os.close(master)


if __name__ == "__main__":
    unittest.main()
