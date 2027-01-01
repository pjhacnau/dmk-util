#!/usr/bin/python3

"""
A series of classes to process disk images containing data formatted with
a specific TRS-80 Operating System.

   Copyright 2025 Peter Howard <pjh@northern-ridge.com.au>

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.

"""

from collections import namedtuple
import logging
import math
import os
import stat
import string
import struct
import sys
import tempfile

logger = logging.getLogger(__name__)

class DiskFormatError(Exception):
    pass


class DiskSpaceError(Exception):
    """
    Raised when a file cannot be allocated in the available disk space.
    """

    def __init__(self, message, **details):
        self.details = details
        super().__init__(message)


class OS_Disk(object):

    Config = namedtuple('Config', ['cyls',
                                   'system',
                                   'dd',
                                   'spc',
                                   'sides',
                                   'granules'])

    def __init__(self, image, verbose):
        self._image = image
        self.verbose = verbose
        self._version = None

    def set_type(self, tp: str):
        self.type = tp

    def version(self):
        return self._version

    @property
    def config(self):
        return self._config

    @config.setter
    def config(self, value):
        self._config = value

    def sanityCheck(self):
        '''
        Compare values set from reading OS config from the image to
        what the image itself thinks
        '''
        if self._config.sides != self._image.sides:
            print("Num sides mismatch: {} vs {}".format(self._config.sides, self._image.sides))
            sys.exit(-2)

    def configAsString(self):
        retval = list()
        if self._config.system is True:
            retval.append("System")
        else:
            retval.append("Data")

        if self._config.dd is True:
            retval.append("DD")
        else:
            retval.append("SD")

        retval.append("{}-sided".format(self._config.sides))

        retval.append("Cylinders {}".format(self._config.cyls))
        retval.append("Granules {}".format(self._config.granules))
        return retval


class LSDOS_Disk(OS_Disk):
    """
    Covers LDOS and LSDOS formats. An LDOS disk could be for the Model I or
    Model III.  LSDOS is only Model 4.

    Information from "Programmers Guide to LDOS/TRSDOS 6" This can be found at
    https://www.tim-mann.org/misosys.html
    """

    class Direntry(object):
        """
        The decoded information for a file as stored in a directory entry(s)
        """

        entry_len = 32

        protectionSet = ('FULL', 'REMOVE', 'RENAME', 'WRITE', 'UPDATE', 'READ',
                      'EXEC', 'NO ACCESS')

        # Decoded attributes
        IN_USE = 0
        FPDE = 1
        FXDE = 2

        @classmethod
        def _unpack_entry(cls, entry):
            """
            Break the raw directory entry into a tuple of values.
            """

            return struct.unpack('BBBBB8s3sHHH',
                                 entry[:22]) + struct.unpack('>HHHHBB', entry[22:])

        @classmethod
        def _entry_attrs(cls, attrs):
            retval = set()
            if (attrs & 0x10) != 0:
                retval.add(cls.IN_USE)
                retval.add(cls.FPDE) if (attrs & 0x80) == 0 else \
                    retval.add(cls.FXDE)
                if cls.FXDE in retval:
                    logger.debug("FXDE in use")

            return retval

        def __init__(self, entry):
            """
            Decode the provided directory entry
            """

            self._raw = bytearray(entry[:self.entry_len])
            self._slot = None
            (attr,
             flags,
             d2,
             self.eof_off,
             self.lrl,
             self.name,
             self.ext,
             self.OP,
             self.UP,
             self.ERN,
             self.e1,
             self.e2,
             self.e3,
             self.e4,
             self.ff,
             self.fp) = self._unpack_entry(entry)
            logger.debug("0x{:x}".format(self.e1))
            self.attr: int = self._entry_attrs(attr)
            self.protection: int = attr & 0x3
            self.name: str = self.name.decode('ISO-8859-1')
            self.ext: str = self.ext.decode('ISO-8859-1')
            logger.debug("EOF offset is {}, LRL is {}, ERN is {}".format(\
                self.eof_off,
                256 if self.lrl == 0 else self.lrl,
                self.ERN))
            logger.debug("FF 0x{:x}, FE 0x{:x}".format(\
                self. ff,
                self.fp))
    class File(object):
        """
        An access class for a file stored on an LSDOS disk image.
        """

        class Extent(object):
            def __init__(self, raw: int):
                self.cylinder = (raw & 0xff00) >> 8
                self.start_gran = (raw & 0xe0) >> 5
                self.granules = (raw & 0x1f) + 1

        def rel_sector(self, sn, extent):
            """
            For a given sector number (sn) referenced to an extent,work
            out what the actual track and sector.

            An extent only mentions the _starting_ cylinder and granule
            (in the cylinder), along with the number of contiguous
            sectors.  As such the sectors can run off into the next
            cylinder.  So the check is to first determine if the
            current sector goes beyond the starting granule.  if it
            does, then work out what granule it is in, and whether that
            goes beyond the starting cylinder.  With that the
            starting cylinder and relative sector get converted
            to actual cylinder and sector on that cylinder.

            """
            sectorsPerGranule = int(self._cfg.spc / self._cfg.granules)
            cylinder = extent.cylinder
            gran = extent.start_gran + int(sn / sectorsPerGranule)
            if gran >= self._cfg.granules:
                logger.debug("Gran overrun")
                increment = int(gran / self._cfg.granules)
                cylinder += increment
                gran -= (increment * self._cfg.granules)
                sn -= (increment * self._cfg.granules * sectorsPerGranule)

            sector = int((gran * sectorsPerGranule) + (sn % sectorsPerGranule))
            return cylinder, sector

        def __init__(self, entries, img, cfg, verbose, disk=None):
            """
            Create the equvalent of a File Control Block.  The file is left
            in the disk image until read/write operations are carried out.

            endtires is a list containing the FPDE for the file, along with
            any FXDEs.
            """

            self._entries = entries
            self._fpde = entries[0]
            self._img = img
            self._cfg = cfg
            self.verbose = verbose
            self._disk = disk
            logger.debug("LRL {} ERN {}".format(self._fpde.lrl, self._fpde.ERN))

        def records(self):
            return self._fpde.ERN

        def _get_sector(self, sn):
            """
            Locate the exact sector on the disk for file sector number sn.
            Read that from the image and return the contents.
            """

            spg = int(self._cfg.spc / self._cfg.granules)
            reached = 0

            for entry in self._entries:
                for ex_r in (entry.e1, entry.e2, entry.e3, entry.e4):
                    if ex_r in (0, 0xffff):
                        continue
                    logger.debug("extent 0x{:x}".format(ex_r))
                    extent = LSDOS_Disk.File.Extent(ex_r)
                    capacity = extent.granules * spg
                    if reached + capacity > sn:
                        return self._img.read_sector(
                            *self._sector_for_extent(sn - reached, extent))
                    reached += capacity

            # If we get here, something went wrong and we can't find
            # the sector.
            raise Exception("Bad entries")

        def _sector_for_extent(self, sn, extent):
            spg = int(self._cfg.spc / self._cfg.granules)
            granule_offset, sector_offset = divmod(sn, spg)
            absolute_granule = extent.start_gran + granule_offset
            cylinder_increment, granule = divmod(
                absolute_granule, self._cfg.granules)
            return (extent.cylinder + cylinder_increment,
                    granule * spg + sector_offset)

        def read(self, rn):
            """
            Read record  number #rn (starting at 0)
            """

            if rn < 0 or rn >= self._fpde.ERN:
                raise IndexError("Record {} out of range".format(rn))

            # Note: if the lrl _is_ 256 the logic before collapses to
            # sector == rn, offset == 0.
            lrl = 256 if self._fpde.lrl == 0 else self._fpde.lrl
            abs_offset = int(rn * lrl)
            sector = int(abs_offset / 256)
            offset = int(abs_offset - (sector * 256))
            logger.debug("read: record {} is at sector {} offset {}".format(rn, sector, offset))
            #deal with offset later
            result = self._get_sector(sector)
            if rn == self._fpde.ERN - 1 and self._fpde.eof_off:
                return result[:self._fpde.eof_off]
            return result

        def _extent_values(self):
            values = []
            for entry in self._entries:
                for raw in (entry.e1, entry.e2, entry.e3, entry.e4):
                    if raw not in (0, 0xffff):
                        values.append(self.Extent(raw))
            return values

        def _granules(self):
            values = []
            for extent in self._extent_values():
                for offset in range(extent.granules):
                    values.append((extent.cylinder, extent.start_gran + offset))
            return values

        def write(self, source):
            """
            Replace the contents of this file with data read from source.
            """

            if self._disk is None:
                raise PermissionError("disk is not writable")
            self._img.ensure_writable()
            data = source.read()
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError("source.read() must return bytes")
            data = bytes(data)

            sectors = int(math.ceil(len(data) / 256.0))
            granules_needed = int(math.ceil(sectors /
                                            (self._cfg.spc / self._cfg.granules)))
            old_granules = self._granules()
            self._disk._free_granules(old_granules)
            available = [granule for granule in
                         self._disk._free_granules_list()
                         if granule not in old_granules]
            if granules_needed > len(old_granules) + len(available):
                self._disk._set_granules(old_granules, True)
                details = {
                    'requested_bytes': len(data),
                    'requested_records': sectors,
                    'requested_granules': granules_needed,
                    'available_bytes': (len(old_granules) + len(available)) *
                                       int(self._cfg.spc / self._cfg.granules) * 256,
                    'available_records': (len(old_granules) + len(available)) *
                                         int(self._cfg.spc / self._cfg.granules),
                    'available_granules': len(old_granules) + len(available)
                }
                message = ("not enough disk space: requested {} bytes/{} "
                           "records/{} granules, available {} bytes/{} "
                           "records/{} granules".format(
                               details['requested_bytes'],
                               details['requested_records'],
                               details['requested_granules'],
                               details['available_bytes'],
                               details['available_records'],
                               details['available_granules']))
                raise DiskSpaceError(message, **details)

            selected = old_granules[:granules_needed]
            selected.extend(available[:granules_needed - len(selected)])
            extents = self._disk._granules_to_extents(selected)
            if len(extents) > (len(self._entry_slots()) + 4 * 255):
                self._disk._set_granules(old_granules, True)
                raise DiskSpaceError(
                    "file requires more directory extents than available",
                    requested_granules=granules_needed,
                    requested_extents=len(extents),
                    available_extents=len(self._entry_slots()) + 4 * 255)
            self._disk._set_granules(selected, True)

            padded = data + bytes(sectors * 256 - len(data))
            sector_index = 0
            for cylinder, granule in selected:
                for sector in range(int(self._cfg.spc / self._cfg.granules)):
                    if sector_index >= sectors:
                        break
                    self._img.write_sector(
                        cylinder,
                        (granule * int(self._cfg.spc / self._cfg.granules)) + sector,
                        padded[sector_index * 256:(sector_index + 1) * 256])
                    sector_index += 1

            slots = self._entry_slots()
            needed_entries = max(1, int(math.ceil(len(extents) / 4.0)))
            while len(slots) < needed_entries:
                slots.append(self._disk._allocate_entry_slot(self._fpde.name,
                                                              self._fpde.ext))
            while len(slots) > needed_entries:
                old_slot = slots.pop()
                self._disk._clear_entry_slot(old_slot)

            for index, slot in enumerate(slots):
                entry = bytearray(32)
                entry[0] = 0x10 if index == 0 else 0x90
                entry[5:13] = self._fpde.name.encode('ISO-8859-1')
                entry[13:16] = self._fpde.ext.encode('ISO-8859-1')
                entry[4] = 0
                entry[3] = len(data) % 256
                entry[20:22] = sectors.to_bytes(2, 'little')
                entry[30] = 0xfe if index + 1 < needed_entries else 0xff
                entry[31] = slots[index + 1] if index + 1 < needed_entries else 0xff
                for extent_index, (cylinder, granule, count) in enumerate(
                        extents[index * 4:(index + 1) * 4]):
                    raw = (cylinder << 8) | (granule << 5) | (count - 1)
                    entry[22 + extent_index * 2:24 + extent_index * 2] = \
                        raw.to_bytes(2, 'big')
                self._disk._write_entry_slot(slot, entry)

            self._entries = [self._disk.dir_entry_by_hit(slot) for slot in slots]
            self._fpde = self._entries[0]

        def _entry_slots(self):
            return [entry._slot for entry in self._entries]

    @classmethod
    def create(cls, filename, verbose=0, format='DMK', tracks=40,
               sides=2, density='double'):
        """
        Create a new empty data disk image.
        """

        from image import DMK_Image

        if format != 'DMK':
            raise NotImplementedError("only DMK image creation is supported")
        if tracks != 40 or sides != 2 or density != 'double':
            raise NotImplementedError(
                "only 40-track double-density double-sided DMK is supported")
        image = DMK_Image.create_blank(filename, tracks, sides)
        return cls(image, verbose, mode='w', _create=True)

    def __init__(self, image=None, verbose=0, mode='r', _create=False,
                 create=False, filename=None, format='DMK', tracks=40,
                 sides=2, density='double'):
        """
        Set up the basic configuration for the supplied image.
        Currently assuming a 5&1/4 inch disk to make track+sector
        information easy.
        """

        if create:
            from image import DMK_Image

            if format != 'DMK':
                raise NotImplementedError(
                    "only DMK image creation is supported")
            if tracks != 40 or sides != 2 or density != 'double':
                raise NotImplementedError(
                    "only 40-track double-density double-sided DMK is supported")
            image = DMK_Image.create_blank(filename, tracks, sides)
            mode = 'w'
            _create = True
        if image is None:
            raise ValueError("an image or create path is required")

        OS_Disk.__init__(self, image, verbose)
        self._mode = mode
        self._image._mode = mode
        self._image._writable = _create or \
            any(flag in mode for flag in ('+', 'w', 'a'))
        self._closed = False
        if _create:
            self._dir_track = 20
            self._initialize_blank()

        s0 = self._image.read_sector(0, 0)
        (b1, b2, b3) = struct.unpack('BBB253x', s0)
        logger.info("Directory on track {}".format(b3))
        self._dir_track = b3
        ds0 = self._image.read_sector(self._dir_track, 0)
        (version, cyls, self._cfg) = \
                struct.unpack('BBB', ds0[0xcb:0xce])
        version_major = version >> 4
        version_minor = version & 0x0f
        if version_major < 1 or version_major > 6:
            raise DiskFormatError(
                "Image does not contain an LDOS/LSDOS directory "
                "(invalid OS version 0x{:02x})".format(version))

        self._version = (version_major, version_minor)
        logger.debug("version {} cyls {} cfg 0x{:x}".format(self._version, cyls, self._cfg))
        if self._version[0] == 6:
            self.set_type('LSDOS')
        else:
            self.set_type('LDOS')
        sides = 2 if (self._cfg & 0x20) else 1
        granules = 6 if (self._cfg & 0x40) else 5
        self.config = self.Config(cyls=cyls + 35,
                                  system=(True if (self._cfg & 0x80) else False),
                                  dd=(True if (self._cfg & 0x40) else False),
                                  spc=(18 if (self._cfg & 0x40) else 10) * sides,
                                  sides=sides,
                                  granules=granules)

    def _initialize_blank(self):
        """
        Initialize the sectors required by an LDOS 5 data disk.
        """

        directory_track = 20
        boot = bytearray(self._image.read_sector(0, 0))
        boot[2] = directory_track
        self._image.write_sector(0, 0, bytes(boot))
        boot = bytearray(self._image.read_sector(0, 1))
        boot[2] = directory_track
        self._image.write_sector(0, 1, bytes(boot))

        gat = bytearray(256)
        gat[:0xc0] = bytes([0xff]) * 0xc0
        for cylinder in range(40):
            gat[cylinder] = 0xc0
            gat[0x60 + cylinder] = 0xc0
        gat[0] = 0xc7
        gat[directory_track] = 0xff
        gat[0x60 + directory_track] = 0xff
        gat[0xcb:0xce] = bytes((0x50, 5, 0x6a))
        gat[0xce:0xd0] = bytes((0xe0, 0x42))
        self._image.write_sector(directory_track, 0, bytes(gat))

        hit = bytearray(256)
        self._image.write_sector(directory_track, 1, bytes(hit))
        for sector in range(2, 36):
            self._image.write_sector(directory_track, sector, bytes(256))

        entry = bytearray(32)
        entry[0] = 0x5d
        entry[5:16] = b'DIR     SYS'
        entry[20:22] = (34).to_bytes(2, 'little')
        entry[22:24] = ((directory_track << 8) | 5).to_bytes(2, 'big')
        slot = self.hash('DIR     SYS')
        self._write_entry_slot(slot, entry)
        hit[slot] = self.hash('DIR     SYS')
        self._image.write_sector(directory_track, 1, bytes(hit))

    def _directory_sector(self, slot):
        return (slot & 0x1f) + 2, slot & 0xe0

    def _read_entry_bytes(self, slot):
        sector, offset = self._directory_sector(slot)
        data = self._image.read_sector(self._dir_track, sector)
        return data[offset:offset + self.Direntry.entry_len]

    def _write_entry_slot(self, slot, entry):
        if len(entry) != self.Direntry.entry_len:
            raise ValueError("directory entry must be 32 bytes")
        sector, offset = self._directory_sector(slot)
        data = bytearray(self._image.read_sector(self._dir_track, sector))
        data[offset:offset + self.Direntry.entry_len] = entry
        self._image.write_sector(self._dir_track, sector, bytes(data))

    def _clear_entry_slot(self, slot):
        self._write_entry_slot(slot, bytes(self.Direntry.entry_len))
        hit = bytearray(self._image.read_sector(self._dir_track, 1))
        hit[slot] = 0
        self._image.write_sector(self._dir_track, 1, bytes(hit))

    def _allocate_entry_slot(self, filename, ext):
        hit = bytearray(self._image.read_sector(self._dir_track, 1))
        aligned_name = filename.ljust(8) + ext.ljust(3)
        start = self.hash(aligned_name)
        for offset in range(len(hit)):
            slot = (start + offset) & 0xff
            if hit[slot] == 0:
                hit[slot] = self.hash(aligned_name)
                self._image.write_sector(self._dir_track, 1, bytes(hit))
                return slot
        raise DiskSpaceError("directory has no free entries",
                             requested_entries=1, available_entries=0)

    def _free_granules_list(self):
        gat = self._image.read_sector(self._dir_track, 0)
        result = []
        for cylinder in range(self._config.cyls):
            for granule in range(self._config.granules):
                if (gat[cylinder] & (1 << granule)) == 0 and \
                        (gat[0x60 + cylinder] & (1 << granule)) == 0:
                    result.append((cylinder, granule))
        return result

    def _set_granules(self, granules, used):
        gat = bytearray(self._image.read_sector(self._dir_track, 0))
        for cylinder, granule in granules:
            if used:
                gat[cylinder] |= 1 << granule
            else:
                gat[cylinder] &= ~(1 << granule)
        self._image.write_sector(self._dir_track, 0, bytes(gat))

    def _free_granules(self, granules):
        self._set_granules(granules, False)

    def _granules_to_extents(self, granules):
        extents = []
        if not granules:
            return extents
        first_cylinder, first_granule = granules[0]
        run_cylinder = first_cylinder
        run_start = first_granule
        run_length = 0
        previous = None
        for cylinder, granule in granules:
            contiguous = previous is not None and \
                cylinder == previous[0] and granule == previous[1] + 1
            if previous is None or contiguous:
                if previous is None:
                    run_cylinder, run_start = cylinder, granule
                run_length += 1
            else:
                while run_length:
                    count = min(run_length, 32)
                    extents.append((run_cylinder, run_start, count))
                    run_start += count
                    run_length -= count
                run_cylinder, run_start, run_length = cylinder, granule, 1
            previous = (cylinder, granule)
        while run_length:
            count = min(run_length, 32)
            extents.append((run_cylinder, run_start, count))
            run_start += count
            run_length -= count
        return extents

    def write(self):
        """
        Atomically write the image back to its original local path.
        """

        self._image.ensure_writable()
        filename = self._image.filename
        if filename is None:
            raise ValueError("image has no local path")

        directory = os.path.dirname(os.path.abspath(filename))
        basename = os.path.basename(filename)
        replacement = None
        try:
            try:
                original_mode = stat.S_IMODE(os.stat(filename).st_mode)
            except FileNotFoundError:
                original_mode = None
            fd, replacement = tempfile.mkstemp(prefix=basename + '.',
                                               dir=directory)
            with os.fdopen(fd, 'wb') as output:
                output.write(self._image.to_bytes())
                output.flush()
                os.fsync(output.fileno())
            if original_mode is not None:
                os.chmod(replacement, original_mode)
            os.replace(replacement, filename)
            replacement = None
        except Exception:
            if replacement is not None:
                try:
                    os.unlink(replacement)
                except OSError as exc:
                    logger.warn("Unable to remove temporary image %s: %s",
                                replacement, exc)
            raise
        finally:
            self._image.close()
            self._closed = True

    @classmethod
    def hash(cls, name: str):
        """
        Hash on a filename 8+3, left-aligned and padded with spaces
        as necessary.

        Logic taken from Sys2.asm in LSDOS source.  Cross-checked against
        logic in SYS2 for TRSDOS2.3 (functionally equivalent)
        """

        res = 0
        for char in name:
            res ^= ord(char)
            # Next two lines achieve Z80 RLCA instruction
            c = (res & 0x80) >> 7
            res = ((res << 1) & 0xff) | c

        if res == 0:
            res += 1

        return res


    def dir_entry_by_hit(self, hit_slot):
        """
        Given a Hash Index Table slot, return the directory entry at the
        corresponding location.
        """

        sn = (hit_slot & 0x1f) + 2
        sector = self._image.read_sector(self._dir_track, sn)
        offset = hit_slot & 0xe0
        f = self.Direntry(sector[offset:offset + self.Direntry.entry_len])
        f._slot = hit_slot
        return f

    def open(self, filename, ext, create=False):
        """
        Return a file object for the specified filename + ext.
        If the file does not exist in the directory the behavior depends
        on the value of create - if False return None, if True create
        a new directory entry and return a new file object (with empty
        file)

        For an exiting file, pull any FXDE entries now and store them in
        the file object.
        """

        if create:
            self._image.ensure_writable()
        if len(filename) > 8 or len(ext) > 3:
            raise ValueError("filename and extension are limited to 8.3")
        aligned_name = filename + ((8 - len(filename)) * ' ') + \
            ext + ((3 - len(ext)) * ' ')
        hash = self.hash(aligned_name)
        HIT = self._image.read_sector(self._dir_track, 1)

        # Given we need to know the exact value where the file is found,
        # use range rather than array slices.
        for i in range(len(HIT)):
            if HIT[i] == hash:
                f = self.dir_entry_by_hit(i)
                if (f.name + f.ext) == aligned_name:
                    entries = list()
                    # Only count an FPDE
                    if f.FPDE in f.attr:
                        entries.append(f)
                        # Extract any FXDEs.
                        ff = f.ff
                        fp = f.fp
                        if ff == 0xfe:
                            logger.debug("Finding FXDEs")
                        while (ff == 0xfe):
                            fx = self.dir_entry_by_hit(fp)
                            assert(fx.name + fx.ext == aligned_name)
                            entries.append(fx)
                            ff = fx.ff
                            fp = fx.fp

                        return self.File(entries,
                                         self._image,
                                         self._config,
                                         self.verbose,
                                         self)
        if not create:
            return None

        entry_slot = self._allocate_entry_slot(filename, ext)
        entry = bytearray(32)
        entry[0] = 0x10
        entry[5:13] = filename.ljust(8).encode('ISO-8859-1')
        entry[13:16] = ext.ljust(3).encode('ISO-8859-1')
        entry[30:32] = b'\xff\xff'
        self._write_entry_slot(entry_slot, entry)
        return self.File([self.dir_entry_by_hit(entry_slot)],
                         self._image,
                         self._config,
                         self.verbose,
                         self)


    def dir(self):
        """
        Read the directory and return as an array of names and metadata
        """

        # In final form, open DIR/SYS and read from there, for now
        # Read directly from sectors.

        retval = list()
        for sector in range(1, self._config.spc):
            sec_dat = self._image.read_sector(self._dir_track, sector)
            num_entries = int(len(sec_dat) / self.Direntry.entry_len)
            for entry in range(num_entries):
                offset = entry * self.Direntry.entry_len
                f = self.Direntry(sec_dat[offset:offset +
                                          self.Direntry.entry_len])
                if self.Direntry.FPDE in f.attr:
                    if f.name.find(' ') != -1:
                        name = f.name[:f.name.find(' ')]
                    else:
                        name = f.name
                    retval.append(('{}/{}'.format(name, f.ext),
                                   LSDOS_Disk.Direntry.protectionSet[f.protection]))

        return retval


class TRSDOS23_Disk(OS_Disk):
    '''
    Covers Model I 2.0-2.3 images

    Information from "TRSDOS 2.3 Decoded and Other Mysteries"
    '''
    def __init__(self, image, verbose):
        OS_Disk.__init__(self, image, verbose)
        self.set_type('TRSDOS2.3')

class TRSDOS13_Disk(OS_Disk):
    '''
    Despite the lower number, TRSDOS 1.3 is for the Model III.

    Information from
    https://www.trs-80.com/sub-reference-dos-trsdos-13-internals.htm
    '''
    def __init__(self, image, verbose):
        OS_Disk.__init__(self, image, verbose)
        self.set_type('TRSDOS1.3')
