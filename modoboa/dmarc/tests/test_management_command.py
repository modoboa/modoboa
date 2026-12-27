"""Management command tests."""

import gzip
import io
import os
import sys
import zipfile
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest import mock

from django.core.management import call_command

from modoboa.admin import factories as admin_factories
from modoboa.lib.tests import ModoTestCase

from . import mixins
from .. import lib, models


class ManagementCommandTestCase(mixins.CallCommandMixin, ModoTestCase):
    """Test management command."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.domain = admin_factories.DomainFactory(name="ngyn.org")

    def test_import_from_archive(self):
        """Import report from archive."""
        self.import_reports()
        self.import_fail_reports()
        self.assertTrue(self.domain.record_set.exists())
        self.assertTrue(
            models.Reporter.objects.filter(org_name="FastMail Pty Ltd").exists()
        )
        # Ensure that reports from Yahoo are processed successfully.
        # These do not contain a sp attribute in policy_published
        self.assertTrue(
            models.Report.objects.filter(
                report_id="1435111091.916236",
                reporter=models.Reporter.objects.get(org_name="Yahoo! Inc."),
            ).exists()
        )

    def test_import_report_with_missing_auth_results_domain(self):
        """Import a report where auth_results have empty or missing domain/result.

        Regression test for #3846: the import would crash with an
        AttributeError when <domain> or <result> elements were missing
        or empty inside <auth_results>.
        """
        from ..lib import import_report

        xml = b"""<?xml version="1.0" encoding="UTF-8" ?>
<feedback>
  <report_metadata>
    <org_name>testprovider.com</org_name>
    <email>noreply-dmarc@testprovider.com</email>
    <report_id>missing-auth-domain-123</report_id>
    <date_range>
      <begin>1622592000</begin>
      <end>1622678399</end>
    </date_range>
  </report_metadata>
  <policy_published>
    <domain>ngyn.org</domain>
    <adkim>r</adkim>
    <aspf>r</aspf>
    <p>none</p>
    <sp>none</sp>
    <pct>100</pct>
  </policy_published>
  <record>
    <row>
      <source_ip>203.0.113.50</source_ip>
      <count>1</count>
      <policy_evaluated>
        <disposition>none</disposition>
        <dkim>pass</dkim>
        <spf>pass</spf>
      </policy_evaluated>
    </row>
    <identifiers>
      <header_from>ngyn.org</header_from>
    </identifiers>
    <auth_results>
      <dkim>
        <domain></domain>
        <result>pass</result>
      </dkim>
      <spf>
        <domain>ngyn.org</domain>
        <result></result>
      </spf>
    </auth_results>
  </record>
  <record>
    <row>
      <source_ip>203.0.113.51</source_ip>
      <count>2</count>
      <policy_evaluated>
        <disposition>none</disposition>
        <dkim>fail</dkim>
        <spf>pass</spf>
      </policy_evaluated>
    </row>
    <identifiers>
      <header_from>ngyn.org</header_from>
    </identifiers>
    <auth_results>
      <dkim>
        <result>fail</result>
      </dkim>
      <spf>
        <result>pass</result>
      </spf>
    </auth_results>
  </record>
</feedback>"""

        import_report(xml)

        report = models.Report.objects.get(report_id="missing-auth-domain-123")
        records = models.Record.objects.filter(report=report).order_by("source_ip")
        self.assertEqual(records.count(), 2)

        # First record: empty <domain> in dkim, empty <result> in spf
        rec1 = records[0]
        self.assertEqual(rec1.source_ip, "203.0.113.50")
        results1 = models.Result.objects.filter(record=rec1)
        dkim_result = results1.get(type="dkim")
        self.assertEqual(dkim_result.domain, "ngyn.org")
        self.assertEqual(dkim_result.result, "pass")
        spf_result = results1.get(type="spf")
        self.assertEqual(spf_result.domain, "ngyn.org")
        self.assertEqual(spf_result.result, "")

        # Second record: missing <domain> element entirely in both
        rec2 = records[1]
        self.assertEqual(rec2.source_ip, "203.0.113.51")
        results2 = models.Result.objects.filter(record=rec2)
        dkim_result2 = results2.get(type="dkim")
        self.assertEqual(dkim_result2.domain, "ngyn.org")
        self.assertEqual(dkim_result2.result, "fail")
        spf_result2 = results2.get(type="spf")
        self.assertEqual(spf_result2.domain, "ngyn.org")
        self.assertEqual(spf_result2.result, "pass")


def _report_xml(
    report_id: str, policy: str = "", reason: str = "", namespace: str = ""
) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<feedback{namespace}>
  <report_metadata>
    <org_name>testprovider.com</org_name>
    <email>noreply-dmarc@testprovider.com</email>
    <report_id>{report_id}</report_id>
    <date_range>
      <begin>1622592000</begin>
      <end>1622678399</end>
    </date_range>
  </report_metadata>
  <policy_published>
    <domain>ngyn.org</domain>
    <p>none</p>
    {policy}
  </policy_published>
  <record>
    <row>
      <source_ip>203.0.113.50</source_ip>
      <count>3</count>
      <policy_evaluated>
        <disposition>none</disposition>
        <dkim>fail</dkim>
        <spf>pass</spf>
        {reason}
      </policy_evaluated>
    </row>
    <identifiers>
      <header_from>ngyn.org</header_from>
    </identifiers>
    <auth_results>
      <spf>
        <domain>ngyn.org</domain>
        <result>pass</result>
      </spf>
    </auth_results>
  </record>
</feedback>""".encode()


class OptionalElementsTestCase(ModoTestCase):
    """Elements the DMARC RFCs make optional must not be required."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.domain = admin_factories.DomainFactory(name="ngyn.org")

    def test_missing_alignment_modes(self):
        """RFC 7489: adkim and aspf are optional (Fastmail leaves them out)."""
        lib.import_report(_report_xml("no-modes", "<sp>none</sp><pct>50</pct>"))
        report = models.Report.objects.get(report_id="no-modes")
        self.assertEqual(report.policy_adkim, "r")
        self.assertEqual(report.policy_aspf, "r")
        self.assertEqual(report.policy_sp, "none")
        self.assertEqual(report.policy_pct, 50)
        self.assertEqual(report.record_set.get().count, 3)

    def test_rfc9990_report(self):
        """RFC 9990: the report has a namespace and there is no pct anymore."""
        lib.import_report(
            _report_xml(
                "rfc9990",
                "<adkim>s</adkim><aspf>s</aspf><testing>n</testing>",
                namespace=' xmlns="urn:ietf:params:xml:ns:dmarc-2.0"',
            )
        )
        report = models.Report.objects.get(report_id="rfc9990")
        self.assertEqual(report.policy_adkim, "s")
        self.assertEqual(report.policy_aspf, "s")
        self.assertEqual(report.policy_sp, "unstated")
        self.assertEqual(report.policy_pct, 100)
        record = report.record_set.get()
        self.assertEqual(record.source_ip, "203.0.113.50")
        self.assertEqual(record.count, 3)
        self.assertEqual(record.result_set.get().result, "pass")

    def test_reason_without_comment(self):
        """The comment of a policy override reason is optional."""
        lib.import_report(
            _report_xml(
                "no-comment",
                "<adkim>r</adkim><aspf>r</aspf><sp>none</sp><pct>100</pct>",
                reason="<reason><type>forwarded</type></reason>",
            )
        )
        record = models.Record.objects.get(report__report_id="no-comment")
        self.assertEqual(record.reason_type, "forwarded")
        self.assertEqual(record.reason_comment, "")


class CompressedReportTestCase(ModoTestCase):
    """Compressed reports must be imported whatever their size is."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.domain = admin_factories.DomainFactory(name="ngyn.org")

    def _import(self, xml: bytes, subtype: str = "zip") -> int:
        """Import a compressed report and return the size of the archive."""
        if subtype == "gzip":
            data = gzip.compress(xml)
        else:
            data = self._zip(xml)
        msg = MIMEMultipart()
        msg.attach(MIMEApplication(data, subtype))
        self.assertFalse(lib.import_report_from_email(msg.as_bytes()))
        return len(data)

    def _zip(self, xml: bytes) -> bytes:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zfile:
            zfile.writestr("google.com!ngyn.org!1622592000!1622678399.xml", xml)
        return archive.getvalue()

    def test_small_report(self):
        size = self._import(_report_xml("small", "<pct>100</pct>"))
        self.assertLess(size, lib.HEADER_SIZE)
        report = models.Report.objects.get(report_id="small")
        self.assertEqual(report.record_set.count(), 1)

    def _check_large_report(self, subtype: str):
        xml = _report_xml("large", "<pct>100</pct>")
        start = xml.index(b"  <record>")
        end = xml.index(b"</feedback>")
        records = [
            xml[start:end].replace(
                b"203.0.113.50", b"10.%d.%d.%d" % (i, i * 7 % 256, i * i % 251)
            )
            for i in range(250)
        ]
        size = self._import(xml[:start] + b"".join(records) + xml[end:], subtype)
        self.assertGreater(size, lib.HEADER_SIZE)
        report = models.Report.objects.get(report_id="large")
        self.assertEqual(report.record_set.count(), 250)

    def test_large_zip_report(self):
        self._check_large_report("zip")

    def test_large_gzip_report(self):
        self._check_large_report("gzip")


def _report_email(xml: bytes) -> bytes:
    msg = MIMEMultipart()
    msg.attach(MIMEText(xml.decode(), "xml"))
    return msg.as_bytes()


MALFORMED_REPORTS = [
    # Truncated XML -> ParseError (a SyntaxError, not a ValueError)
    b'<?xml version="1.0" encoding="UTF-8" ?>\n<feedback><report_metadata>',
    # Well-formed but no <report_metadata> -> AttributeError
    b'<?xml version="1.0" encoding="UTF-8" ?>\n<feedback><record/></feedback>',
]


class MalformedReportTestCase(mixins.CallCommandMixin, ModoTestCase):
    """Malformed reports must be skipped, not crash the importer."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.domain = admin_factories.DomainFactory(name="ngyn.org")

    def test_pipe_malformed_report_exits_with_dataerr(self):
        for xml in MALFORMED_REPORTS:
            with self.subTest(xml=xml):
                sys.stdin = io.StringIO(_report_email(xml).decode())
                with self.assertRaisesMessage(SystemExit, "65"):
                    call_command(
                        "import_aggregated_report", "--pipe", stdout=io.StringIO()
                    )

    @mock.patch("modoboa.dmarc.lib.getpass.getpass", return_value="password")
    @mock.patch("builtins.input", return_value="user")
    @mock.patch("modoboa.dmarc.lib.imaplib.IMAP4")
    def test_imap_malformed_report_does_not_block_batch(self, imap_mock, *args):
        path = os.path.join(
            os.path.dirname(__file__),
            "reports",
            "Report_Domain_ngyn.org_Submitter_fastmail.com_Report-ID_2015.06.23.5672770.eml",
        )
        with open(path, "rb") as fp:
            good = fp.read()
        messages = [_report_email(xml) for xml in MALFORMED_REPORTS] + [good]
        conn = imap_mock.return_value
        conn.search.return_value = (
            "OK",
            [b" ".join(b"%d" % (i + 1) for i in range(len(messages)))],
        )
        conn.fetch.side_effect = [
            ("OK", [(b"%d (RFC822)" % (i + 1), msg), b")"])
            for i, msg in enumerate(messages)
        ]
        call_command("import_aggregated_report", "--imap", stdout=io.StringIO())
        self.assertEqual(conn.fetch.call_count, len(messages))
        self.assertTrue(models.Report.objects.filter(report_id="5672770").exists())
