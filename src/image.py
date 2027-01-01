#!/usr/bin/python3
"""
A series of classes to hold the contents of disk images.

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

(JV1, JV3, DMK, HARD, NOTSUPP) = range(5)

from collections import namedtuple
import io
import logging
import os
from os import path
import string
import struct
import sys

Geometry = namedtuple('Geometry', 'sides tracks')

logger = logging.getLogger(__name__)

def determine_format(filename:str):
    """
    What format disk image are we looking at?  Approach:

    - First check for JV1.  As this has to be of size (256 * 10 * {tracks})
      where {tracks} is usually 35, and JV3 and DMK are going to
      be larger, a simple size check gets used

    - Now check for  DMK as the opening 16 byte header should be fairly
      easy to decode.  Only "virtual" format supported.

    - Finally, look for JV3.

    - If we get here, not supported.
    """

    flen = path.getsize(filename)
    if flen == JV1_Image.TRACKS * JV1_Image.TRACK_SIZE:
        return JV1

    with open(filename, 'rb') as f:
        f.seek(0)
        try:
            h = Hard_Image.read_header(f)
            if h.id1 == 0x56 and h.id2 == 0xcb:
                return HARD
        except:
            pass

        f.seek(0)
        hdr = DMK_Image.read_header(f)
        if (hdr.wp == 0) or (hdr.wp == 0xff):
            if hdr.fmt == 0x12345678:
                print("No Physical DMK")
                return NOTSUPP
            if hdr.fmt == 0:
                if (hdr.tracklen >= 16) and (hdr.tracklen <= 0x4000):
                    return DMK

        f.seek(JV3_Image.HEADER_ARRAY, 0)
        (c,) = struct.unpack('B', f.read(1))
        if (c == 0) or (c == 0xff):
           return JV3


    return NOTSUPP

class FormatError(Exception):
    pass


class Image(object):

    def __init__(self,
                 format:str,
                 filename:str=None,
                 mode='r',
                 image:io.BytesIO=None):
        """
        Base constructor of a disk image.  This will either:

          - read the contents of the supplied file into a BytesIO buffer, or
          - use the BytesIO buffer provided in image for that purpose (if
            specified this takes precedence over reading).

        Using a BytesIO buffer allows for in-memory modification without
        affecting the on-disk image, and starting with no on-disk image.
        """
        binary_mode = 'rb' if mode == 'r' else 'r+b'
        self._format = format
        self._path = filename
        self._mode = mode
        self._writable = any(flag in mode for flag in ('+', 'w', 'a'))
        if image is not None:
            self._file = image
        else:
            with open(filename, binary_mode) as f:
                self._file = io.BytesIO(f.read())
                self._geo = None

    def format(self):
        return self._format

    @property
    def writable(self):
        return self._writable

    @property
    def filename(self):
        return self._path

    def ensure_writable(self):
        if not self._writable:
            raise PermissionError("image was opened read-only")

    def write_sector(self, track:int, sector:int, data:bytes):
        raise NotImplementedError

    def to_bytes(self):
        return self._file.getvalue()

    def close(self):
        if not self._file.closed:
            self._file.close()

    def _write_at(self, offset, data):
        self.ensure_writable()
        self._file.seek(offset, 0)
        self._file.write(data)

    def _setGeometry(self, g):
        self._geo = g

    @property
    def tracks(self):
        return 0 if self._geo is None else self._geo.tracks

    @property
    def sides(self):
        return 0 if self._geo is None else self._geo.sides

class JV1_Image(Image):
    """
    Process a JV1 disk image.  Main reference:
    https://www.tim-mann.org/trs80/dskspec.html

    The JV1 format is quite basic:

      - One side
      - 35 tracks
      - 10 sectors per track, each sector 256 bytes

    Essentially a Model 1 floppy disk and nothing else.
    """
    SIDES = 1
    TRACKS = 35
    SECTORS_PER_TRACK = 10
    SECTOR_SIZE = 256
    TRACK_SIZE = SECTORS_PER_TRACK * SECTOR_SIZE
    def __init__(self, filename:str=None, mode='r'):
        Image.__init__(self, 'JV1', filename, mode)
        Image._setGeometry(self, Geometry(JV1_Image.SIDES,
                                          JV1_Image.TRACKS))

    def read_track(self, track:int):
        offset = track * JV1_Image.TRACK_SIZE
        self._file.seek(offset)
        return self._file.read(JV1_Image.TRACK_SIZE)

    def read_sector(self, track:int, sector:int) -> bytes:

        #
        # As JV1 is fixed-format 256 byte sectors, 10 sectors per track,
        # calculation is fairly simple
        #
        offset = (track * JV1_Image.TRACK_SIZE) + \
            (sector * JV1_Image.SECTOR_SIZE)
        self._file.seek(offset)
        return self._file.read(JV1_Image.SECTOR_SIZE)

    def write_sector(self, track:int, sector:int, data:bytes):
        if len(data) != JV1_Image.SECTOR_SIZE:
            raise ValueError("sector data must be 256 bytes")
        offset = (track * JV1_Image.TRACK_SIZE) + \
            (sector * JV1_Image.SECTOR_SIZE)
        self._write_at(offset, data)

class JV3_Image(Image):
    """
    Process a JV3 disk image.  Main reference:
    https://www.tim-mann.org/trs80/dskspec.html

    JV3 is so-named as it attempts to specifically cover the Model III (and 4
    by extension)

    It has two blocks of sectors with an array of headers followed by the
    associated data.  A single char for the write protect flag sits between
    the headers and data in the first block (an equivalent padding char sits
    in the second block)It is focused around the operation of the Western
    Digital WD1791/3 floppy controller, and models single and double density
    sectors.

    """
    SECTOR_HEADERS = 2901
    HEADER_SIZE = 3
    HEADER_ARRAY = SECTOR_HEADERS * HEADER_SIZE
    Header = namedtuple('Header', 'track sector flags')

    # JV3 flag bit definitions
    FLAG_SIDE = 0x10         # Side 1 indicator
    FLAG_ERROR = 0x20        # Error indicator
    FLAG_ENCRYPTED = 0x40    # Encrypted sector
    FLAG_SIZE_MASK = 0x03    # Size bits
    FLAG_DAM = 0x08          # Data Address Mark type
    FLAG_SIDE_CRC_ERR = 0x80 # Side/CRC error

    @classmethod
    def iToO(cls, index):
        """
        Convert header record index to byte offset
        """
        return index * JV3_Image.HEADER_SIZE

    def __init__(self, use_f8 = False, filename=None, mode='r'):
        Image.__init__(self, 'JV3', filename, mode)
        self._file.seek(0, 0)
        #
        # Ok
        #
        headers = self._file.read(self.HEADER_ARRAY)
        self._headers = list()
        lastTrack = 0
        lastSector = 0
        sides = 1
        for i in range(self.SECTOR_HEADERS):
            idx = self.iToO(i)
            idx_1 = self.iToO(i + 1)
            header = JV3_Image.Header._make(struct.unpack('BBB', headers[idx:idx_1]))
            if header.flags != 0xff:
                if header.track > lastTrack:
                    lastTrack = header.track
                if header.sector > lastSector:
                    lastSector = header.sector
                if (header.flags & 0x10) != 0:
                    sides = 2

            self._headers.append(header)

        self._use_f8 = use_f8

        Image._setGeometry(self, Geometry(sides,
                                          lastTrack + 1))
    @classmethod
    def _sec_size(cls, hdr, use_f8):
        """
        Calculate sector size based on flags.
        Returns size in bytes: 128, 256, 512, or 1024
        """
        if ((hdr.flags & 0x60) == 0x20) and use_f8: # empty and care
            ibm_sz = (hdr.flags & cls.FLAG_SIZE_MASK) ^ 2
        else:
            ibm_sz = (hdr.flags & cls.FLAG_SIZE_MASK) ^ 1

        return 128 * pow(2, ibm_sz) if ibm_sz <= 2 else 1024

    def read_sector(self, track, sector):
        """
        Read a single sector by track and sector number.
        Returns sector data or None if not found.
        """
        i = 0
        sz = 0
        for h in self._headers:
            if (h.track == track) and (h.sector == sector):
                break
            i += 1
            sz += self._sec_size(h, self._use_f8)

        if i == len(self._headers):
            return None

        #print ("t {} s {} at entry {} flags {:x}".format(track, sector, i, f))
        h = self._headers[i]
        this_sz = self._sec_size(h, self._use_f8)
        if False: #(f & 0x60) == 0x20:
            return struct.pack('B', 0) * this_sz
        else:
            self._file.seek((self.HEADER_ARRAY + 1) + sz, 0)
            return self._file.read(this_sz)

    def _sector_data_offset(self, track:int, sector:int):
        offset = 0
        for h in self._headers:
            if (h.track == track) and (h.sector == sector):
                return (self.HEADER_ARRAY + 1) + offset, self._sec_size(h, self._use_f8)
            if h.flags != 0xff:
                offset += self._sec_size(h, self._use_f8)
        return None

    def write_sector(self, track:int, sector:int, data:bytes):
        location = self._sector_data_offset(track, sector)
        if location is None:
            raise KeyError("sector {}:{} not found".format(track, sector))
        offset, size = location
        if len(data) != size:
            raise ValueError("sector data must be {} bytes".format(size))
        self._write_at(offset, data)
    def read_track(self, track:int) -> bytes:
        """
        Read all sectors from a specified track.
        Returns concatenated sector data as bytes.
        """
        track_data = bytearray()

        # Find all sectors on this track
        sector_numbers = set()
        for h in self._headers:
            if h.track == track and h.flags != 0xff:
                sector_numbers.add(h.sector)

        # Sort sectors and read them
        for sector in sorted(sector_numbers):
            sector_data = self.read_sector(track, sector)
            if sector_data is not None:
                track_data.extend(sector_data)

        return bytes(track_data) if track_data else None

    def get_sector_info(self, track, sector):
        """
        Get detailed information about a specific sector.
        Returns dictionary with sector metadata or None if not found.
        """
        for i, h in enumerate(self._headers):
            if (h.track == track) and (h.sector == sector):
                return {
                    'track': h.track,
                    'sector': h.sector,
                    'flags': h.flags,
                    'side': 1 if (h.flags & self.FLAG_SIDE) else 0,
                    'has_error': (h.flags & self.FLAG_ERROR) != 0,
                    'encrypted': (h.flags & self.FLAG_ENCRYPTED) != 0,
                    'sector_size': self._sec_size(h, self._use_f8),
                    'header_index': i,
                    'size_code': h.flags & self.FLAG_SIZE_MASK,
                    'dam_type': 'FB' if (h.flags & self.FLAG_DAM) else 'F8',
                }
        return None

    def get_geometry(self):
        """
        Return detailed geometry information.
        """
        # Count actual sectors per track (on side 0)
        sectors_per_track = 0
        for h in self._headers:
            if (h.track == 0) and ((h.flags & self.FLAG_SIDE) == 0) and (h.flags != 0xff):
                sectors_per_track += 1

        # Calculate total data size
        total_data_size = sum(self._sec_size(h) for h in self._headers if h.flags != 0xff)

        return {
            'sides': self.sides,
            'tracks': self.tracks,
            'sectors_per_track': sectors_per_track,
            'total_sectors': len([h for h in self._headers if h.flags != 0xff]),
            'header_size': self.HEADER_ARRAY,
            'total_data_size': total_data_size,
            'format': 'JV3'
        }

    def validate_header(self):
        """
        Validate JV3 image integrity.
        Returns dictionary with validation results.
        """
        # Check for reasonable track/sector values
        valid_tracks = all(h.track < 256 for h in self._headers if h.flags != 0xff)
        valid_sectors = all(h.sector < 256 for h in self._headers if h.flags != 0xff)

        # Check for at least some valid sectors
        valid_sectors_exist = len([h for h in self._headers if h.flags != 0xff]) > 0

        # Check header termination
        proper_termination = all(h.flags == 0xff for h in self._headers[self.SECTOR_HEADERS - 10:])

        return {
            'valid_tracks': valid_tracks,
            'valid_sectors': valid_sectors,
            'sectors_exist': valid_sectors_exist,
            'proper_termination': proper_termination,
            'total_headers': self.SECTOR_HEADERS,
            'used_slots': len([h for h in self._headers if h.flags != 0xff])
        }

    def list_sectors(self, track=None):
        """
        List all sectors, optionally filtered by track.
        Returns list of sector information dictionaries.
        """
        sectors_list = []

        for h in self._headers:
            if h.flags == 0xff:
                continue

            if track is not None and h.track != track:
                continue

            sectors_list.append({
                'track': h.track,
                'sector': h.sector,
                'side': 1 if (h.flags & self.FLAG_SIDE) else 0,
                'size': self._sec_size(h),
                'flags': '0x{:02x}'.format(h.flags),
                'error': (h.flags & self.FLAG_ERROR) != 0,
            })

        return sorted(sectors_list, key=lambda x: (x['track'], x['side'], x['sector']))

    def get_sector_data_offset(self, track, sector):
        """
        Get the file offset where sector data begins.
        Useful for debugging or direct file access.
        """
        offset = 0
        for h in self._headers:
            if (h.track == track) and (h.sector == sector):
                return self.HEADER_ARRAY + 1 + offset
            if h.flags != 0xff:
                offset += self._sec_size(h)

        return None

class DMK_Image(Image):
    """
    Process the contents of a _virtual_ DMK image.  Main reference:
http://cpmarchives.classiccmp.org//trs80/mirrors/www.discover-net.net/~dmkeil/trs80/trstech.htm#Technical-DMK-disks
    """
    VDISK_HDR = 16
    IDAM_SIZE = 128
    Header = namedtuple('Header', 'wp tracks tracklen flags fmt')
    HDRSTR = '<BBHB7xL'

    # Flag definitions
    FLAG_SINGLE_SIDED = 0x10
    FLAG_SINGLE_DENSITY = 0x40
    FLAG_IGNORE_DENSITY = 0x80
    FLAG_DOUBLE_DENSITY = 0x00

    @classmethod
    def read_header(cls, f) -> Header:
        return cls.Header._make(struct.unpack(cls.HDRSTR,
                                              f.read(cls.VDISK_HDR)))

    @classmethod
    def create_blank(cls, filename, tracks=40, sides=2,
                     tracklen=0x1800):
        """
        Create an in-memory blank double-density DMK image.
        """

        if sides not in (1, 2):
            raise ValueError("DMK images must have one or two sides")
        header = struct.pack(cls.HDRSTR, 0, tracks, tracklen,
                             cls.FLAG_SINGLE_SIDED if sides == 1 else 0,
                             0)
        image = bytearray(header)
        for cylinder in range(tracks):
            for side in range(sides):
                track = bytearray(b'\x4e' * tracklen)
                for sector in range(18):
                    pointer = 0x100 + (sector * 0x140)
                    track[sector * 2:sector * 2 + 2] = \
                        pointer.to_bytes(2, 'little')
                    track[pointer - 15:pointer] = bytes(12) + b'\xa1' * 3
                    ident = bytes((0xfe, cylinder, side, sector, 1))
                    track[pointer:pointer + 5] = ident
                    track[pointer + 5:pointer + 7] = cls.crc16(
                        b'\xa1' * 3 + ident).to_bytes(2, 'big')
                    data_mark = pointer + 10
                    track[pointer + 7:data_mark] = b'\xa1' * 3
                    track[data_mark] = 0xfb
                    track[data_mark + 1:data_mark + 257] = bytes(256)
                    track[data_mark + 257:data_mark + 259] = cls.crc16(
                        b'\xa1' * 3 + b'\xfb' + bytes(256)).to_bytes(2, 'big')
                image.extend(track)
        return cls(filename=filename,
                   mode='w',
                   image=io.BytesIO(bytes(image)))

    def __init__(self, filename:str=None, mode='r', image:io.BytesIO=None):
        Image.__init__(self, 'DMK', filename, mode, image)
        self._file.seek(0, 0)
        hdr = DMK_Image.read_header(self._file)
        self._wp = hdr.wp
        self._ntracks = hdr.tracks
        self._tracklen = hdr.tracklen
        self._sides = 1 if (hdr.flags & self.FLAG_SINGLE_SIDED) else 2
        self._sden = (hdr.flags & self.FLAG_SINGLE_DENSITY) != 0
        self._ignden = (hdr.flags & 0x80) != 0
        self._sectors_per_side = 10 if self._sden else 18
        self._curtrack = self._curside = -1
        self._trackstart = 16
        self._trackheader_sz = 0x80
        Image._setGeometry(self, Geometry(self._sides,
                                          self._ntracks))

    def _sector_location(self, tracknum, sector):
        """
        Convert logical cylinder/sector addressing to a DMK track record.

        Double-sided DMK images store side 0 and side 1 consecutively for
        each cylinder, while the disk formats handled by this utility expose
        both sides as one logical track.
        """
        if self._sides == 1:
            return tracknum, sector

        side, physical_sector = divmod(sector, self._sectors_per_side)
        return (tracknum * self._sides) + side, physical_sector

    def _read_track(self, tracknum):
        loc = self._trackstart + (tracknum * self._tracklen)
        self._file.seek(loc, 0)
        track_data = self._file.read(self._tracklen)

        if len(track_data) != self._tracklen:
            raise FormatError("Expected {} bytes, got {}".format(self._tracklen, len(track_data)))

        return track_data

    def _parse_idam_list(self, track_data):
        """
        Parse the IDAM (Index Data Address Mark) list from track header.
        Returns list of IDAM offsets and sector information.
        """
        idam_list = []
        idam_bytes = struct.unpack('<' + 'H' * int(self.IDAM_SIZE / 2),
                                   track_data[:self.IDAM_SIZE])

        for idam_offset in idam_bytes:
            if idam_offset == 0:
                break

            # Extract actual offset (lower 14 bits)
            actual_offset = idam_offset & 0x3fff
            # Check if this is a data mark (bit 15 = 1 means data mark)
            is_data_mark = (idam_offset & 0x8000) != 0

            idam_list.append({
                'offset': actual_offset,
                'is_data_mark': is_data_mark
            })

        return idam_list

    def _parse_sector_header(self, track_data, idam_offset):
        """
        Parse sector header information at given offset.
        Returns dictionary with track, sector, size, and CRC info.
        """
        if idam_offset + 7 > len(track_data):
            return None

        try:
            # FE marker should be at idam_offset
            if track_data[idam_offset] != 0xfe:
                return None

            (track, head, sector, size_code, crc) = \
                struct.unpack('<BBBBH', track_data[idam_offset + 1:idam_offset + 7])

            # Calculate sector size: 128 * 2^size_code
            sector_size = 128 * (1 << size_code) if size_code <= 3 else 0

            return {
                'track': track,
                'head': head,
                'sector': sector,
                'size_code': size_code,
                'sector_size': sector_size,
                'crc': crc
            }
        except:
            return None

    def _find_sector_data_offset(self, track_data, idam_list, target_sector):
        """
        Find the data offset for a specific sector.
        Returns offset and size, or None if not found.
        """
        logger.debug("find_sector_data_offset()")

        for i, idam in enumerate(idam_list):
            sector_info = self._parse_sector_header(track_data, idam['offset'])
            if sector_info is None:
                continue
            logger.debug(sector_info)
            if sector_info['sector'] == target_sector:
                # Now it gets . . . "interesting" according to:
                # https://retrocomputing.stackexchange.com/questions/15282/understanding-the-dmk-disk-image-file-format-used-by-trs-80-emulators
                # you keep going till you find an 0xfb of 0xf8 marker,
                # mirroring how a _real_ disk would work.
                data_offset = idam['offset'] + 7 + 3
                while (track_data[data_offset] != 0xfb) and (track_data[data_offset] != 0xf8):
                    data_offset += 1
                return data_offset + 1, sector_info['sector_size']

        return None

    def read_track(self, tracknum:int, raw=False):
        """
        Read raw track data from specified track number.
        If raw=False, returns track data without IDAM list.
        """
        logger.info('read_track({}, {})'.format(tracknum, raw))
        track_data = self._read_track(tracknum * self._sides)

        if raw:
            return track_data
        else:
            # Return data after IDAM list
            return track_data[self.IDAM_SIZE:]

    def old_read_sector(self, tracknum, sector):
        print("Read track {} sector {}".format(tracknum, sector))
        track = self.read_track(tracknum, raw=True)
        if len(track) != self._tracklen:
            print("Expected {} got {}".format(self._tracklen, len(track)))
            sys.exit(-1)

        idamps = struct.unpack('<' + 'H' * int(self._trackheader_sz / 2),
                               track[:self._trackheader_sz])
        for idamp in idamps:
            if idamp == 0:
                break
            idamp &= 0x3fff
            p = track[idamp]
            if p != 0xfe:
                continue
            (t,sd,sec,bc,crc) = \
                struct.unpack('<BBBBH', track[idamp + 1:idamp + 7])
            print("0x{:x} -> {} {}".format(idamp, sec, bc))
            if sec == sector:
                return track[idamp + 7:idamp + 263]

    def read_sector(self, tracknum:int, sector:int):
        """
        Read a single sector from specified track.
        Returns sector data or None if not found.
        """
        logger.debug("read_sector({}, {})".format(tracknum, sector))
        physical_track, physical_sector = self._sector_location(tracknum, sector)
        track_data = self._read_track(physical_track)
        if track_data is None:
            return None

        idam_list = self._parse_idam_list(track_data)
        logger.debug("IDAM list has {} entries".format(len(idam_list)))
        result = self._find_sector_data_offset(track_data, idam_list, physical_sector)

        if result is None:
            return None
        logger.debug("({:x}, {:x})".format(*result))
        data_offset, sector_size = result

        if data_offset + sector_size > len(track_data):
            return None

        return track_data[data_offset:data_offset + sector_size]

    @staticmethod
    def crc16(data, crc=0xffff):
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                if crc & 0x8000:
                    crc = ((crc << 1) ^ 0x1021) & 0xffff
                else:
                    crc = (crc << 1) & 0xffff
        return crc

    def write_sector(self, tracknum:int, sector:int, data:bytes):
        physical_track, physical_sector = self._sector_location(tracknum, sector)
        track_data = bytearray(self._read_track(physical_track))
        idam_list = self._parse_idam_list(track_data)
        result = self._find_sector_data_offset(track_data, idam_list, physical_sector)
        if result is None:
            raise KeyError("sector {}:{} not found".format(tracknum, sector))
        data_offset, sector_size = result
        if sector_size != len(data):
            raise ValueError("sector data must be {} bytes".format(sector_size))
        track_base = self._trackstart + (physical_track * self._tracklen)
        track_data[data_offset:data_offset + sector_size] = data
        dam = track_data[data_offset - 1]
        crc = self.crc16(bytes((0xa1, 0xa1, 0xa1, dam)) + bytes(data))
        track_data[data_offset + sector_size:data_offset + sector_size + 2] = \
            crc.to_bytes(2, 'big')
        self._write_at(track_base, bytes(track_data))

    def list_sectors(self, tracknum):
        """
        List all sectors on a specified track.
        Returns list of sector information dictionaries.
        """
        track_data = self.read_track(tracknum, raw=True)
        if track_data is None:
            return []

        sectors = []
        idam_list = self._parse_idam_list(track_data)

        for idam in idam_list:
            sector_info = self._parse_sector_header(track_data, idam['offset'])
            if sector_info is None:
                continue

            sectors.append({
                'track': sector_info['track'],
                'head': sector_info['head'],
                'sector': sector_info['sector'],
                'size_code': sector_info['size_code'],
                'sector_size': sector_info['sector_size'],
                'crc': '0x{:04x}'.format(sector_info['crc']),
                'idam_offset': idam['offset'],
                'is_data_mark': idam['is_data_mark']
            })

        return sectors

    def get_sector_info(self, tracknum, sector):
        """
        Get detailed information about a specific sector.
        Returns dictionary with sector metadata or None if not found.
        """
        track_data = self.read_track(tracknum, raw=True)
        if track_data is None:
            return None

        idam_list = self._parse_idam_list(track_data)

        for idam in idam_list:
            sector_info = self._parse_sector_header(track_data, idam['offset'])
            if sector_info is None:
                continue

            if sector_info['sector'] == sector:
                return {
                    'track': sector_info['track'],
                    'head': sector_info['head'],
                    'sector': sector_info['sector'],
                    'size_code': sector_info['size_code'],
                    'sector_size': sector_info['sector_size'],
                    'crc': '0x{:04x}'.format(sector_info['crc']),
                    'file_offset': self._trackstart + (tracknum * self._tracklen) + idam['offset'],
                    'data_offset': self._trackstart + (tracknum * self._tracklen) + idam['offset'] + 11
                }

        return None

    def get_geometry(self):
        """
        Return detailed geometry information from DMK header.
        """
        # Calculate sectors per track from track length
        # This is approximate since sector sizes can vary
        sectors_per_track = 0

        # Sample first track to count sectors
        if self._ntracks > 0:
            track_data = self.read_track(0, raw=True)
            if track_data is not None:
                idam_list = self._parse_idam_list(track_data)
                sectors_per_track = len(idam_list)

        return {
            'sides': self._sides,
            'tracks': self._ntracks,
            'track_length': self._tracklen,
            'sectors_per_track': sectors_per_track,
            'sector_size': 256,  # Common size
            'density': 'Single' if self._sden else 'Double',
            'write_protected': self._wp,
            'ignore_density': self._ignden,
            'header_size': self.VDISK_HDR,
            'idam_size': self.IDAM_SIZE,
            'format': 'DMK Virtual'
        }

    def validate_header(self):
        """
        Validate DMK image header and structure.
        Returns dictionary with validation results.
        """
        checks = {
            'valid_write_protect': self._wp in [0x00, 0xff],
            'tracks_reasonable': 0 < self._ntracks <= 256,
            'track_length_reasonable': (16 <= self._tracklen <= 0x4000),
            'track_length_multiple_128': (self._tracklen % 128) == 0,
            'write_protected': self._wp,
            'single_sided': self._sides == 1,
            'double_sided': self._sides == 2,
            'double_density': not self._sden,
            'single_density': self._sden
        }
        return checks

    def validate_track(self, tracknum):
        """
        Validate integrity of a specific track.
        Returns dictionary with track validation results.
        """
        if tracknum >= self._ntracks:
            return None

        track_data = self.read_track(tracknum, raw=True)
        if track_data is None:
            return None

        idam_list = self._parse_idam_list(track_data)
        sectors = self.list_sectors(tracknum)

        validation = {
            'track_number': tracknum,
            'idam_entries': len(idam_list),
            'sectors_found': len(sectors),
            'idam_offsets_valid': all(0 < idam['offset'] < self._tracklen for idam in idam_list),
            'all_sectors_have_headers': all(s['sector_size'] > 0 for s in sectors),
            'sectors': sectors
        }

        return validation

    def get_track_sectors(self, tracknum):
        """
        Get all sector data from a track as dictionary.
        Returns dict mapping sector numbers to sector data.
        """
        sectors_dict = {}
        sectors = self.list_sectors(tracknum)

        for sector_info in sectors:
            sector_num = sector_info['sector']
            sector_data = self.read_sector(tracknum, sector_num)
            if sector_data is not None:
                sectors_dict[sector_num] = sector_data

        return sectors_dict

    def get_file_structure(self):
        """
        Return a complete overview of the DMK file structure.
        Useful for debugging and analysis.
        """
        structure = {
            'header': {
                'offset': 0,
                'size': self.VDISK_HDR,
                'write_protected': self._wp,
                'tracks': self._ntracks,
                'track_length': self._tracklen,
                'density': 'Single' if self._sden else 'Double'
            },
            'tracks': []
        }

        for track_num in range(min(self._ntracks, 10)):  # Limit to first 10 for brevity
            track_offset = self._trackstart + (track_num * self._tracklen)
            structure['tracks'].append({
                'track_number': track_num,
                'file_offset': track_offset,
                'idam_offset': track_offset,
                'data_offset': track_offset + self.IDAM_SIZE,
                'sectors': self.list_sectors(track_num)
            })

        return structure

class Hard_Image(Image):
    """
    Process an image of a "Matthew Reed Hard disk".  Unline the
    other images, the contents here were worked out from the XTRS source,
    starting with
    https://github.com/TimothyPMann/xtrs/blob/master/reed.h
    """
    Header = namedtuple('Header',
                        'id1 id2 ver chksum blks mb4 media flag1 flag2 flag3 crtr dfmt mm dd yy res1 dparm cyl sec gran dcyl label res2')
    HDRSTR = '<BBBBBBBBBBBBBBB12sBBBBB32s192s'
    HLEN = 256

    @classmethod
    def read_header(cls, f) -> Header:
        return cls.Header._make(struct.unpack(cls.HDRSTR, f.read(cls.HLEN)))

    def __init__(self, filename=None, mode='r'):
        Image.__init__(self, 'Hard', filename, mode)
        self._file.seek(0, 0)
        self._header = Hard_Image.read_header(self._file)
        Image._setGeometry(self, Geometry(1, self._header.cyl))
        self._sector_size = 256
        self._track_offset = self.HLEN

    @property
    def sectors_per_cylinder(self):
        """Return the hard-image sector count, including the 256 sentinel."""
        return self._header.sec or 256

    def read_sector(self, cylinder:int, sector:int):
        """
        Read a single sector from hard disk image.
        Parameters correspond to CHS (Cylinder-Head-Sector) addressing.
        """
        if cylinder >= self._header.cyl:
            logger.warning("Attempt to read cylinder {} but only {} available".format(cylinder, self._header.cyl))
            return None
        if sector >= self.sectors_per_cylinder:
            logger.warning("Attempt to read sector {} but only {} available".format(
                sector, self.sectors_per_cylinder))
            return None

        # Calculate offset: (cylinder * sectors_per_cylinder) + sector
        sectors_per_cylinder = self.sectors_per_cylinder
        sector_number = (cylinder * sectors_per_cylinder) + sector
        offset = self._track_offset + (sector_number * self._sector_size)

        self._file.seek(offset, 0)
        return self._file.read(self._sector_size)

    def write_sector(self, cylinder:int, sector:int, data:bytes):
        if len(data) != self._sector_size:
            raise ValueError("sector data must be {} bytes".format(self._sector_size))
        if cylinder >= self._header.cyl:
            raise IndexError("cylinder {} is out of range".format(cylinder))
        if sector >= self.sectors_per_cylinder:
            raise IndexError("sector {} is out of range".format(sector))
        sectors_per_cylinder = self.sectors_per_cylinder
        sector_number = (cylinder * sectors_per_cylinder) + sector
        offset = self._track_offset + (sector_number * self._sector_size)
        self._write_at(offset, data)

    def read_track(self, cylinder:int):
        """
        Read all sectors from a track (cylinder).
        """
        track_data = bytearray()
        for sector in range(self.sectors_per_cylinder):
            sector_data = self.read_sector(cylinder, sector)
            if sector_data is None:
                return None
            track_data.extend(sector_data)

        return bytes(track_data)

    def get_geometry(self):
        """
        Return detailed geometry information from header.
        """
        return {
            'cylinders': self._header.cyl,
            'sectors_per_track': self.sectors_per_cylinder,
            'sector_size': self._sector_size,
            'block_size': self._header.blks if self._header.blks > 0 else 0x4000,
            'media_type': self._header.media,
            'granule_size': self._header.gran
        }

    def validate_header(self):
        """
        Validate the hard disk image header.
        """
        checks = {
            'magic_valid': self._header.id1 == 0x56 and self._header.id2 == 0xcb,
            'has_cylinders': self._header.cyl > 0,
            'has_sectors': self.sectors_per_cylinder > 0,
            'version_ok': self._header.ver <= 3,
            'reasonable_cylinders': self._header.cyl <= 2048,
            'reasonable_sectors': self.sectors_per_cylinder <= 256
        }
        return checks

def create_image(fname:str, mode='r'):

    fmt = determine_format(fname)

    if fmt == JV1:
        return JV1_Image(filename=fname,
                         mode=mode)
    elif fmt == JV3:
        return JV3_Image(filename=fname,
                         mode=mode)
    elif fmt == DMK:
        return DMK_Image(filename=fname,
                         mode=mode)
    elif fmt == HARD:
        return Hard_Image(filename=fname,
                          mode=mode)
    else:
        return None
