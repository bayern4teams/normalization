"""Unit tests for URLNormalizer — Source.txt §42, §99."""

from __future__ import annotations

import pytest
from normalizers.url import URLNormalizer
from normcore.context import NormalizationContext
from normcore.enums import FieldSemanticType, MissingKind, NormalizationStatus, QualityFlag


@pytest.fixture
def normalizer() -> URLNormalizer:
    return URLNormalizer()


def _ctx() -> NormalizationContext:
    return NormalizationContext(field_name="u", semantic_type=FieldSemanticType.URL)


@pytest.mark.unit
class TestProtocolShape:
    def test_supported_types(self, normalizer: URLNormalizer) -> None:
        assert normalizer.supported_types == frozenset({FieldSemanticType.URL})

    def test_version(self, normalizer: URLNormalizer) -> None:
        assert normalizer.version().name == "URLNormalizer"


@pytest.mark.unit
class TestMissingValues:
    def test_none(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize(None, _ctx())
        assert result.original_kind is MissingKind.NULL

    def test_empty(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("", _ctx())
        assert result.original_kind is MissingKind.EMPTY_STRING


@pytest.mark.unit
class TestSchemeAndHost:
    def test_scheme_lowercased(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("HTTP://example.com/", _ctx())
        assert result.display.startswith("http://")

    def test_host_lowercased(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("http://EXAMPLE.com/", _ctx())
        # ADR-025: the canonical form adds `www.` to a bare registrable host.
        assert result.structured["host"] == "www.example.com"
        assert result.structured["canonical_form"] is True

    def test_missing_scheme_or_host_is_invalid(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("not a url", _ctx())
        assert result.normalization_status is NormalizationStatus.INVALID


@pytest.mark.unit
class TestDefaultPortRemoval:
    def test_http_default_port_removed(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("http://example.com:80/", _ctx())
        assert ":80" not in result.display

    def test_https_default_port_removed(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com:443/", _ctx())
        assert ":443" not in result.display

    def test_non_default_port_kept(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("http://example.com:8080/", _ctx())
        assert ":8080" in result.display


@pytest.mark.unit
class TestPercentEncodingNormalization:
    def test_unreserved_char_decoded(self, normalizer: URLNormalizer) -> None:
        """Source.txt §42: percent-encoding normalized "where safe" — '~'
        (0x7E) is RFC 3986 unreserved, always safe to decode."""
        result = normalizer.normalize("https://example.com/a%7Eb", _ctx())
        assert "%7E" not in result.display
        assert "~" in result.display

    def test_reserved_char_stays_encoded(self, normalizer: URLNormalizer) -> None:
        """'/' (0x2F) is reserved — decoding it inside a path segment would
        change the URL's structure, so it must stay encoded."""
        result = normalizer.normalize("https://example.com/a%2Fb", _ctx())
        assert "%2F" in result.display

    def test_hex_digits_uppercased(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com/a%2fb", _ctx())
        assert "%2F" in result.display
        assert "%2f" not in result.display


@pytest.mark.unit
class TestIdnNormalization:
    def test_unicode_host_converted_to_punycode(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://münchen.de/", _ctx())
        # ADR-025: punycode first, then the canonical rule adds www.
        assert result.structured["host"] == "www.xn--mnchen-3ya.de"
        assert result.structured["is_idn"] is True

    def test_ascii_host_not_marked_idn(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com/", _ctx())
        assert result.structured["is_idn"] is False


@pytest.mark.unit
class TestTrailingSlashPolicy:
    def test_root_path_equivalent_in_comparison(self, normalizer: URLNormalizer) -> None:
        with_slash = normalizer.normalize("https://example.com/", _ctx())
        without_slash = normalizer.normalize("https://example.com", _ctx())
        assert with_slash.comparison == without_slash.comparison

    def test_non_root_trailing_slash_never_stripped_from_display(
        self, normalizer: URLNormalizer
    ) -> None:
        result = normalizer.normalize("https://example.com/path/", _ctx())
        assert result.display.endswith("/path/")


@pytest.mark.unit
class TestTrackingParams:
    def test_tracking_param_detected_but_not_removed(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com/?utm_source=x&y=1", _ctx())
        assert result.structured["tracking_params_detected"] == ["utm_source"]
        assert "utm_source=x" in result.display  # never silently stripped
        assert QualityFlag.POTENTIAL_COLLISION in result.flags

    def test_no_tracking_params_no_flag(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com/?y=1", _ctx())
        assert result.structured["tracking_params_detected"] == []
        assert QualityFlag.POTENTIAL_COLLISION not in result.flags


@pytest.mark.unit
class TestFragmentPreserved:
    def test_fragment_kept(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("https://example.com/#section", _ctx())
        assert result.display.endswith("#section")


@pytest.mark.unit
class TestOriginalNeverMutated:
    def test_original_field_is_raw_input(self, normalizer: URLNormalizer) -> None:
        raw = "HTTP://Example.COM:80/Path/"
        result = normalizer.normalize(raw, _ctx())
        assert result.original == raw


@pytest.mark.unit
class TestBareHostnameRepair:
    """A real 1.27M-row website column rejected 97% of its values as "not
    an absolute URL" because they were written `www.example.com`. The
    repair must fix those without turning arbitrary text into a URL.
    ADR-025: the repaired value is no longer AMBIGUOUS — the canonical
    rule states `http`, so the value normalizes like any other."""

    def test_bare_hostname_normalizes_to_the_canonical_form(
        self, normalizer: URLNormalizer
    ) -> None:
        # Used to be AMBIGUOUS at 0.5 with two candidates (PART1 N3); the
        # owner's canonical rule (ADR-025) resolved the scheme to http.
        result = normalizer.normalize("www.boutrosfonts.com", _ctx())
        assert result.normalization_status is NormalizationStatus.NORMALIZED
        assert result.display == "http://www.boutrosfonts.com/"
        assert result.confidence == 0.9
        assert normalizer.validate("www.boutrosfonts.com", _ctx()).is_valid

    def test_bare_hostname_with_path_and_query(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("example.com/path?a=1", _ctx())
        assert result.display == "http://www.example.com/path?a=1"

    def test_assumption_is_disclosed_not_silent(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("www.example.com", _ctx())
        assert result.structured["scheme_assumed"] is True
        assert result.structured["declared_scheme"] is None
        assert QualityFlag.PARSER_FALLBACK in result.flags
        assert result.warnings
        assert result.comparison is not None

    def test_explicit_scheme_is_canonicalized_without_the_flag(
        self, normalizer: URLNormalizer
    ) -> None:
        result = normalizer.normalize("http://example.com", _ctx())
        assert result.display == "http://www.example.com/"
        assert result.structured["scheme_assumed"] is False
        assert result.structured["declared_scheme"] == "http"
        assert QualityFlag.PARSER_FALLBACK not in result.flags
        assert result.confidence == 1.0

    @pytest.mark.parametrize(
        "value",
        [
            "mailto:a@b.com",  # real scheme, empty netloc, host-shaped tail
            "tel:+15551234",
            "3.14",
            "192.168.1.1",
            "hello world",
            "not a url",
            "//example.com",
        ],
    )
    def test_non_hostnames_are_still_invalid(self, normalizer: URLNormalizer, value: str) -> None:
        result = normalizer.normalize(value, _ctx())
        assert result.normalization_status is NormalizationStatus.INVALID

    def test_original_is_preserved_through_a_repair(self, normalizer: URLNormalizer) -> None:
        result = normalizer.normalize("www.example.com", _ctx())
        assert result.original == "www.example.com"


@pytest.mark.unit
class TestCanonicalForm:
    """ADR-025 (owner decision 2026-12-03): one stored shape per website
    field. The table below is the agreed rule, agreed case by case — each
    row is a case whose naive-regex handling would break something."""

    @pytest.mark.parametrize(
        ("value", "display"),
        [
            # scheme collapses to http; bare registrable host gains www.
            ("https://acme.ir", "http://www.acme.ir/"),
            ("http://www.acme.ir", "http://www.acme.ir/"),
            ("acme.ir", "http://www.acme.ir/"),
            ("HTTP://WWW.ACME.IR/", "http://www.acme.ir/"),
            # never a double www
            ("https://www.www.acme.ir/", "http://www.www.acme.ir/"),
            # real subdomains keep their host — never www-prefixed
            ("https://de.wikipedia.org/wiki/AI", "http://de.wikipedia.org/wiki/AI"),
            ("https://mail.acme.ir/mail", "http://mail.acme.ir/mail"),
            # multi-part public suffixes resolved by the PSL, not by counting labels
            ("https://example.co.uk", "http://www.example.co.uk/"),
            ("https://example.ac.id", "http://www.example.ac.id/"),
            # IP and LAN hosts never get www; non-default ports survive
            ("http://10.10.9.127:5050/app", "http://10.10.9.127:5050/app"),
            ("http://localhost:3000/x", "http://localhost:3000/x"),
            ("https://example.com:8443/app", "http://www.example.com:8443/app"),
            # default ports of the DECLARED scheme drop, they do not resurface
            ("https://example.com:443/x", "http://www.example.com/x"),
            ("HTTP://example.com:80", "http://www.example.com/"),
            # path case and query preserved; empty path becomes "/"
            ("https://example.com/Page?utm_source=x", "http://www.example.com/Page?utm_source=x"),
            ("https://example.com/path/", "http://www.example.com/path/"),
            # IDN punycodes first, then the canonical rule applies
            ("https://例え.jp/パス", "http://www.xn--r8jz45g.jp/パス"),
            ("https://xn--mgbaam7n89.com", "http://www.xn--mgbaam7n89.com/"),
            # non-web schemes are not web pages: left exactly alone
            ("ftp://files.acme.ir/pub", "ftp://files.acme.ir/pub"),
        ],
    )
    def test_canonical_table(self, normalizer: URLNormalizer, value: str, display: str) -> None:
        result = normalizer.normalize(value, _ctx())
        assert result.normalization_status is NormalizationStatus.NORMALIZED
        assert result.display == display

    def test_the_three_spellings_collapse_to_one_key(self, normalizer: URLNormalizer) -> None:
        """The owner's motivating case: three spellings of one company site
        now store and compare as one value."""
        forms = [
            normalizer.normalize(v, _ctx())
            for v in ("https://acme.ir", "http://www.acme.ir", "acme.ir")
        ]
        assert len({f.display for f in forms}) == 1
        assert len({f.comparison for f in forms}) == 1
        assert forms[0].display == "http://www.acme.ir/"

    def test_declared_scheme_survives_in_structured(self, normalizer: URLNormalizer) -> None:
        """The rewrite drops the scheme from the stored value; `structured`
        keeps what the source declared, so nothing is unreportable."""
        s = normalizer.normalize("https://acme.ir", _ctx()).structured
        assert s["scheme"] == "http"
        assert s["declared_scheme"] == "https"

    def test_comparison_and_display_agree_on_the_canonical_root(
        self, normalizer: URLNormalizer
    ) -> None:
        a = normalizer.normalize("https://acme.ir/", _ctx())
        b = normalizer.normalize("acme.ir", _ctx())
        assert a.display == b.display == "http://www.acme.ir/"
        assert a.comparison == b.comparison


@pytest.mark.unit
class TestRegistrableDomain:
    """D9: PSL-derived keys are additive and abstain rather than guess."""

    def test_host_with_non_domain_characters_abstains(self, normalizer: URLNormalizer) -> None:
        s = normalizer.normalize("http://a b.com/", _ctx()).structured
        assert s["registrable_domain"] is None
        assert s["registrable_domain_reason"] == "host has characters a domain name cannot carry"

    @pytest.mark.parametrize(
        ("value", "domain", "suffix", "private"),
        [
            ("https://b.a.co.uk/x", "a.co.uk", "co.uk", False),
            ("https://x.github.io/", "x.github.io", "github.io", True),
            ("https://例え.jp/", "xn--r8jz45g.jp", "jp", False),
        ],
    )
    def test_listed_suffix(
        self, normalizer: URLNormalizer, value: str, domain: str, suffix: str, private: bool
    ) -> None:
        s = normalizer.normalize(value, _ctx()).structured
        assert (s["registrable_domain"], s["public_suffix"], s["is_private_suffix"]) == (
            domain,
            suffix,
            private,
        )
        assert s["registrable_domain_reason"] is None

    @pytest.mark.parametrize(
        "value", ["http://192.0.2.1/", "http://localhost/", "http://foo.notatld/"]
    )
    def test_abstains_with_reason(self, normalizer: URLNormalizer, value: str) -> None:
        result = normalizer.normalize(value, _ctx())
        assert result.normalization_status is NormalizationStatus.NORMALIZED
        assert result.structured["registrable_domain"] is None
        assert result.structured["registrable_domain_reason"]


@pytest.mark.unit
@pytest.mark.parametrize("value", [":.AA", "http://example.com:abc/", "http://example.com:99999/"])
def test_a_port_that_is_no_port_is_invalid_not_a_crash(
    normalizer: URLNormalizer, value: str
) -> None:
    # Found by the property test (Hypothesis, `:.AA`, rule L6): `.port` raises ValueError.
    result = normalizer.normalize(value, _ctx())
    assert result.normalization_status is NormalizationStatus.INVALID
    assert result.display == value
