"""PSCI handoff from the firmware FDT to XNU's canonical ADT node."""
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

from . import devicetree
from .util import Error


class AdtHandoff(unittest.TestCase):
    def adt(self, firmware, cpus=2, config=None):
        entries = ''.join(f'cpu@{i} {{ compatible = "arm,cpu"; reg = <{i}>; }};' for i in range(cpus))
        source = f'''/dts-v1/;
        / {{
            compatible = "test,board"; model = "test";
            #address-cells = <1>; #size-cells = <1>;
            memory@80000000 {{ device_type = "memory"; reg = <0x80000000 0x10000000>; }};
            cpus {{ #address-cells = <1>; #size-cells = <0>; timebase-frequency = <19200000>; {entries} }};
            {firmware}
        }};'''
        with tempfile.TemporaryDirectory() as directory:
            dtb = Path(directory) / 'test.dtb'
            subprocess.run(['dtc', '-q', '-O', 'dtb', '-o', dtb, '-'], input=source, text=True, check=True)
            return devicetree.generate(dtb, config or {})

    def test_iommu_aperture_uses_parent_cell_widths(self):
        def domain(geometry):
            return ('psci { compatible = "arm,psci-1.0"; method = "smc"; }; '
                    'dma-domain { unixnu,adt-name = "dma"; qcom,iommu-geometry = <' + geometry + '>; };')
        tag = b'qcom,iommu-geometry'.ljust(32, b'\0') + struct.pack('<IQQ', 16, 0x40000000, 0x10000000)
        self.assertIn(tag, self.adt(domain('0x40000000 0x10000000')))
        for invalid in ('0x40000000', '0x40000000 0'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(Error, 'IOVA'):
                self.adt(domain(invalid))

    def test_low_peripheral_window(self):
        def export(address):
            return ('mailbox { unixnu,adt-name = "ipcc"; reg = <' + hex(address) + ' 0x1000>; };')
        for address, base in ((0x406000, 0x400000), (0x16c00000, 0x16000000)):
            with self.subTest(address=address):
                raw = self.adt(export(address), cpus=1)
                top = (address + 0x1000 + (1 << 24) - 1) & ~((1 << 24) - 1)
                self.assertIn(struct.pack('<32sIQQQ', b'ranges', 24, 0, base, top - base), raw)
                self.assertIn(struct.pack('<32sIQQ', b'reg', 16, address - base, 0x1000), raw)
        with self.assertRaisesRegex(Error, 'non-zero base'):
            self.adt(export(0), cpus=1)

    def test_smmu_stream_table_shapes(self):
        for key, width in (('qcom,handoff-smrs', 2), ('qcom,actlr', 3)):
            def encode(values):
                entry = devicetree.FdtNode('smmu', properties={key: struct.pack(f'>{len(values)}I', *values)})
                return dict(devicetree.hardware_properties(entry, {}))[key]
            record = (0xabcd, 0xff) if width == 2 else (0xabcd, 0xff, 0x12345678)
            self.assertEqual(encode(record * 2), struct.pack(f'<{width * 2}I', *(record * 2)))
            for bad in ((), record[:-1], (0x10000, *record[1:]), (record[0], 0x10000, *record[2:])):
                with self.subTest(key=key, cells=bad), self.assertRaisesRegex(Error, key):
                    encode(bad)

    def test_usb_phy_specifiers(self):
        psci = 'psci { compatible = "arm,psci-1.0"; method = "smc"; };'
        providers = ('hs: phy-hs { unixnu,adt-name = "hs"; phandle = <0x201>; #phy-cells = <0>; };'
                     'ss: phy-ss { unixnu,adt-name = "ss"; phandle = <0x202>; #phy-cells = <1>; };')
        def usb(phys):
            return 'usb { unixnu,adt-name = "usb"; phys = <' + phys + '>; };'
        raw = self.adt(psci + providers + usb('&hs &ss 9'))
        self.assertIn(struct.pack('<32sIIII', b'phys', 12, 0x201, 0x202, 9), raw)
        for phys in ('&ss', '&hs 0x9999'):
            with self.subTest(phys=phys), self.assertRaisesRegex(Error, 'phys'):
                self.adt(psci + providers + usb(phys))
        unexported = providers.replace('unixnu,adt-name = "hs";', '')
        with self.assertRaisesRegex(Error, 'phys provider missing from the ADT'):
            self.adt(psci + unexported + usb('&hs'))

    def test_darwin_provider_handles(self):
        providers = ('gic: gic { unixnu,adt-name = "intc"; phandle = <21>; interrupt-controller; #interrupt-cells = <3>; };'
                     'dma: dma { unixnu,adt-name = "dma"; phandle = <22>; };'
                     'spare: spare { unixnu,adt-name = "spare"; phandle = <23>; };')
        device = ('bus { interrupt-parent = <&gic>; device { unixnu,adt-name = "device";'
                  ' interrupts = <0 20 4>; iommu-parent = <&dma &spare>; }; };')
        raw = self.adt(providers + device, cpus=1)
        for handle in (21, 22, 23):
            self.assertEqual(raw.count(struct.pack('<32sII', b'AAPL,phandle', 4, handle)), 1)
        self.assertIn(struct.pack('<32sIII', b'iommu-parent', 8, 22, 23), raw)
        self.assertNotIn(b'AAPL,phandle', self.adt(providers, cpus=1))
        for before, after, why in [('unixnu,adt-name = "intc";', '', 'interrupt controller'),
                                   ('interrupt-controller;', '', 'interrupt controller'),
                                   ('unixnu,adt-name = "dma";', '', 'iommu-parent'),
                                   ('phandle = <22>;', 'phandle = <22>; AAPL,phandle = <21>;', 'AAPL,phandle')]:
            with self.subTest(before=before), self.assertRaisesRegex(Error, why):
                self.adt(providers.replace(before, after) + device, cpus=1)

    def test_loader_seed_reservation(self):
        psci = 'psci { compatible = "arm,psci-1.0"; method = "smc"; };'
        for size in (64, 256):
            config = {'payload': {'adt': {'loader_random_seed_bytes': size}}}
            expected = struct.pack('<32sI', b'darwinboot-random-seed', size) + bytes(size)
            self.assertIn(expected, self.adt(psci, config=config))
        for size in (True, '64', 0, 63, 257):
            with self.subTest(size=size), self.assertRaisesRegex(Error, 'loader_random_seed_bytes'):
                self.adt(psci, config={'payload': {'adt': {'loader_random_seed_bytes': size}}})
        for key in ('random-seed', 'darwinboot-random-seed'):
            with self.subTest(key=key), self.assertRaisesRegex(Error, 'random seed'):
                self.adt(psci, config={'adt': {'chosen': {'bytes': {key: '00'}}}})

    def test_both_conduits_on_one_or_more_cpus(self):
        for method in ('smc', 'hvc'):
            psci = f'psci {{ compatible = "arm,psci-1.0"; method = "{method}"; }};'
            for cpus in (1, 2):
                with self.subTest(method=method, cpus=cpus):
                    adt = self.adt('soc {' + psci + '};', cpus)
                    expected = devicetree.node('psci', [('compatible', b'arm,psci-1.0\0'), ('method', method.encode() + b'\0')])
                    self.assertEqual(adt.count(expected), 1)
                    self.assertIn(expected, self.adt(psci, cpus))

    def test_disabled_and_ambiguous_firmware(self):
        psci = 'psci { compatible = "arm,psci-0.2"; method = "smc"; };'
        disabled = 'soc { status = "disabled";' + psci + '};'
        expected = devicetree.node('psci', [('compatible', b'arm,psci-0.2\0'), ('method', b'smc\0')])
        self.assertNotIn(expected, self.adt(disabled, 1))
        self.assertIn(expected, self.adt(disabled + psci))
        with self.assertRaisesRegex(Error, 'PSCI'):
            self.adt(disabled)
        with self.assertRaisesRegex(Error, 'PSCI'):
            self.adt(psci + 'soc {' + psci + '};')

    def test_missing_or_invalid_method(self):
        for prop in ('', 'method = "other";', 'method = "smc", "";', 'method = [73 6d 63];'):
            with self.subTest(prop=prop), self.assertRaisesRegex(Error, 'PSCI'):
                self.adt('psci { compatible = "arm,psci-1.0";' + prop + '};')
