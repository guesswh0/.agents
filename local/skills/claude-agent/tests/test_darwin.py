import ctypes
import errno
from pathlib import Path
import sys
import unittest
from unittest import mock

with mock.patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]
):
    import _darwin


class DarwinGroupTests(unittest.TestCase):
    def library(self, statuses, later_members=None):
        library = mock.Mock()
        enumerations = 0

        def listpids(kind, pgid, buffer, size):
            nonlocal enumerations
            members = (
                statuses
                if enumerations == 0 or later_members is None
                else later_members
            )
            enumerations += 1
            returned = list(members)[: len(buffer)]
            for index, pid in enumerate(returned):
                buffer[index] = pid
            return len(returned) * ctypes.sizeof(ctypes.c_int)

        def pidinfo(pid, flavor, arg, buffer, size):
            self.assertEqual(arg, 1)
            info = ctypes.cast(buffer, ctypes.POINTER(_darwin._BSDShortInfo)).contents
            info.pid = pid
            info.pgid = 123
            info.status = statuses[pid]
            return ctypes.sizeof(info)

        library.proc_listpids.side_effect = listpids
        library.proc_pidinfo.side_effect = pidinfo
        return library

    def test_only_empty_or_confirmed_zombie_groups_are_finished(self):
        for statuses, expected in (
            ({}, True),
            ({10: 5, 11: 5}, True),
            ({10: 2}, False),
            ({10: 4}, False),
            ({10: 0}, False),
            ({10: 5, 11: 2}, False),
        ):
            with self.subTest(statuses=statuses):
                library = self.library(statuses)
                with mock.patch.object(_darwin, "_libproc", return_value=library):
                    self.assertEqual(_darwin.group_is_finished(123), expected)

    def test_new_group_members_require_inspection(self):
        library = self.library({10: 5}, later_members=[10, 11])
        with mock.patch.object(_darwin, "_libproc", return_value=library):
            self.assertFalse(_darwin.group_is_finished(123))

    def test_full_enumeration_buffer_is_expanded_before_inspection(self):
        library = self.library({pid: 5 for pid in range(10, 75)})
        with mock.patch.object(_darwin, "_libproc", return_value=library):
            self.assertTrue(_darwin.group_is_finished(123))
        self.assertEqual(library.proc_pidinfo.call_count, 65)

    def test_disappeared_member_requires_confirmation(self):
        for remaining, expected in (([], True), ([10], False)):
            with self.subTest(remaining=remaining):
                library = self.library({10: 5}, later_members=remaining)

                def vanished(*args):
                    ctypes.set_errno(errno.ESRCH)
                    return 0

                library.proc_pidinfo.side_effect = vanished
                with mock.patch.object(_darwin, "_libproc", return_value=library):
                    self.assertEqual(_darwin.group_is_finished(123), expected)

    def test_unavailable_or_ambiguous_inspection_is_not_finished(self):
        for failure in ("load", "list", "truncated", "partial", "denied", "moved"):
            with self.subTest(failure=failure):
                library = self.library({10: 5})
                if failure == "list":
                    library.proc_listpids.side_effect = lambda *args: -1
                elif failure == "truncated":
                    library.proc_listpids.side_effect = lambda *args: args[-1]
                elif failure == "partial":
                    library.proc_pidinfo.side_effect = lambda *args: 4
                elif failure == "denied":

                    def denied(*args):
                        ctypes.set_errno(errno.EPERM)
                        return 0

                    library.proc_pidinfo.side_effect = denied
                elif failure == "moved":
                    read_info = library.proc_pidinfo.side_effect

                    def moved(*args):
                        size = read_info(*args)
                        info = ctypes.cast(
                            args[3], ctypes.POINTER(_darwin._BSDShortInfo)
                        ).contents
                        info.pgid = 456
                        return size

                    library.proc_pidinfo.side_effect = moved
                with mock.patch.object(
                    _darwin,
                    "_libproc",
                    return_value=library,
                    side_effect=OSError("unavailable") if failure == "load" else None,
                ):
                    self.assertFalse(_darwin.group_is_finished(123))
                if failure == "truncated":
                    self.assertEqual(library.proc_listpids.call_count, 6)
