package com.deepfake.orchestrator.report;

import java.io.ByteArrayOutputStream;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.Map;
import java.util.regex.Pattern;

import org.openpdf.text.Document;
import org.openpdf.text.Font;
import org.openpdf.text.FontFactory;
import org.openpdf.text.PageSize;
import org.openpdf.text.Paragraph;
import org.openpdf.text.Phrase;
import org.openpdf.text.pdf.PdfPCell;
import org.openpdf.text.pdf.PdfPTable;
import org.openpdf.text.pdf.PdfWriter;
import org.springframework.stereotype.Service;

import com.deepfake.orchestrator.dto.response.AnalysisResponse;
import com.deepfake.orchestrator.entity.AnalysisStatus;
import com.deepfake.orchestrator.entity.AnalysisType;
import com.deepfake.orchestrator.entity.AudioApplicability;

/**
 * Renders a one-page analysis report PDF from the API view. Semester 1: title + a field table over
 * safe scalar fields only (no user-controlled strings, no HTML) — Grad-CAM embeds land in semester 2.
 * Fusion rows come from {@code fusionDetails} through a whitelist of known keys and enum values
 * (docs/contracts/fusion-contract.md); legacy rows without it render as before.
 * Stateless, so the singleton is shared across requests.
 */
@Service
public class ReportPdfService {

    private static final Font TITLE = FontFactory.getFont(FontFactory.HELVETICA_BOLD, 16);
    private static final Font LABEL = FontFactory.getFont(FontFactory.HELVETICA_BOLD, 11);
    private static final Font VALUE = FontFactory.getFont(FontFactory.HELVETICA, 11);
    private static final Font FOOTER = FontFactory.getFont(FontFactory.HELVETICA_OBLIQUE, 8);

    private static final Pattern VERSION = Pattern.compile("[a-z0-9][a-z0-9.-]{0,39}");
    private static final Map<String, String> STRATEGIES = Map.of("LINEAR_V1", "LINEAR_V1", "FOUR_STATE", "FOUR_STATE");
    private static final Map<String, String> BASES = Map.of(
            "AV", "Audio + video", "VIDEO_ONLY", "Video only", "AUDIO_ONLY", "Audio only");
    static final String UNCERTAIN_NOTICE = "Inconclusive: automated evidence is not decisive enough "
            + "for a binary verdict; manual review recommended";
    static final String NO_FACE_NOTICE = "Not detected; scene-level analysis only";

    public byte[] render(AnalysisResponse a) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        Document doc = new Document(PageSize.A4, 56, 56, 64, 56);
        try {
            PdfWriter.getInstance(doc, out);
            doc.open();

            Paragraph title = new Paragraph("DeepfakeDetector — Analysis Report", TITLE);
            title.setSpacingAfter(16f);
            doc.add(title);

            doc.add(fields(a));

            Paragraph footer = new Paragraph("Generated at " + Instant.now(), FOOTER);
            footer.setSpacingBefore(24f);
            doc.add(footer);

            doc.close();
        } catch (Exception e) { // OpenPDF throws checked DocumentException; a render failure is a 500
            throw new IllegalStateException("PDF render failed for " + a.id(), e);
        }
        return out.toByteArray();
    }

    private PdfPTable fields(AnalysisResponse a) {
        PdfPTable table = new PdfPTable(2);
        table.setWidthPercentage(100);
        row(table, "Analysis ID", a.id().toString());
        row(table, "Type", a.type().name());
        row(table, "Status", a.status().name());
        row(table, "Verdict", a.verdict());
        if ("UNCERTAIN".equals(a.verdict())) {
            row(table, "Inconclusive", UNCERTAIN_NOTICE);
        }
        row(table, "Confidence", plain(a.confidence()));
        row(table, "Video probability", plain(a.videoProb()));
        row(table, "Audio probability", plain(a.audioProb()));
        if (a.type() == AnalysisType.FULL && a.status() == AnalysisStatus.COMPLETED
                && a.audioProb() == null && a.details() != null
                && a.details().get("audio") instanceof java.util.Map<?, ?> audio
                && AudioApplicability.isNotApplicable(audio)) {
            row(table, "Audio applicability", "Not applicable (" + audio.get("reason") + ")");
            row(table, "Result basis", "Video only (no audio score); confidence uses video only");
        }
        if (a.fusionDetails() != null) {
            fusionRows(table, a.fusionDetails());
        }
        row(table, "Created at", String.valueOf(a.createdAt()));
        row(table, "Updated at", String.valueOf(a.updatedAt()));
        return table;
    }

    private void fusionRows(PdfPTable table, Map<String, Object> fusion) {
        String strategy = fusion.get("appliedStrategy") instanceof String s ? STRATEGIES.get(s) : null;
        String version = fusion.get("version") instanceof String v && VERSION.matcher(v).matches() ? v : null;
        if (strategy != null || version != null) {
            row(table, "Fusion method", (strategy == null ? "—" : strategy) + " / " + (version == null ? "—" : version));
        }
        String basis = fusion.get("basis") instanceof String b ? b : null;
        if (basis != null && BASES.containsKey(basis)) {
            row(table, "Fusion basis", BASES.get(basis));
        }
        row(table, "Fused fake probability", number(fusion.get("pFake")));
        row(table, "Linear (legacy) score", number(fusion.get("linearProb")));
        if (fusion.get("states") instanceof Map<?, ?> states) {
            if ("AV".equals(basis)) {
                row(table, "Real video / Real audio", number(states.get("pRvRa")));
                row(table, "Fake video / Real audio", number(states.get("pFvRa")));
                row(table, "Real video / Fake audio", number(states.get("pRvFa")));
                row(table, "Fake video / Fake audio", number(states.get("pFvFa")));
            } else if ("VIDEO_ONLY".equals(basis)) {
                row(table, "Real video", number(states.get("pRv")));
                row(table, "Fake video", number(states.get("pFv")));
            } else if ("AUDIO_ONLY".equals(basis)) {
                row(table, "Real audio", number(states.get("pRa")));
                row(table, "Fake audio", number(states.get("pFa")));
            }
        }
        if (fusion.get("reliability") instanceof Map<?, ?> reliability
                && Boolean.FALSE.equals(reliability.get("faceFound"))) {
            row(table, "Face", NO_FACE_NOTICE);
        }
    }

    // Numbers only: anything else renders as a dash, never as text.
    private static String number(Object value) {
        if (!(value instanceof Number n)) {
            return null;
        }
        try {
            return new BigDecimal(n.toString()).toPlainString();
        } catch (NumberFormatException notFinite) {
            return null;
        }
    }

    private void row(PdfPTable table, String label, String value) {
        table.addCell(cell(new Phrase(label, LABEL)));
        table.addCell(cell(new Phrase(value == null ? "—" : value, VALUE)));
    }

    private PdfPCell cell(Phrase phrase) {
        PdfPCell cell = new PdfPCell(phrase);
        cell.setPadding(6f);
        return cell;
    }

    private static String plain(BigDecimal v) {
        return v == null ? null : v.toPlainString();
    }
}
