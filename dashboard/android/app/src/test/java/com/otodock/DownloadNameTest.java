package com.otodock;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import org.junit.Test;

/** The name a download is saved under: the answer's own name or the
 *  address's, kept to one plain segment the phone's storage takes. */
public class DownloadNameTest {

    private static String saved(String contentDisposition) {
        return MainActivity.cleanDownloadName(MainActivity.dispositionName(contentDisposition));
    }

    @Test
    public void theAnswersNameIsKeptEncodedOrPlain() {
        assertEquals("Brief 2026.pdf", saved("attachment; filename*=utf-8''Brief%202026.pdf"));
        assertEquals("plan.docx", saved("attachment; filename=\"plan.docx\""));
        assertNull(saved("attachment"));
        assertNull(saved(null));
    }

    @Test
    public void aCharsetTheShellDoesNotKnowFallsBackToThePlainName() {
        assertEquals("plan.docx", saved("attachment; filename*=x-unknown''plan%20b.docx; filename=\"plan.docx\""));
        assertNull(saved("attachment; filename*=x-unknown''plan.docx"));
    }

    @Test
    public void aNameKeepsNoFolderNoControlCharacterAndNoLeadingDot() {
        assertEquals("evil.pdf", MainActivity.cleanDownloadName("..\\..\\.evil.pdf"));
        assertEquals("evil.pdf", MainActivity.cleanDownloadName("../../evil.pdf"));
        assertEquals("ab.pdf", MainActivity.cleanDownloadName("a\nb.pdf"));
        assertNull(MainActivity.cleanDownloadName("..."));
    }

    @Test
    public void aTitleKeepsNoCharacterThePhonesStorageRefuses() {
        assertEquals("Summer 2026 clip V2, with North Harbour on the intro (cut 3).mp4",
                MainActivity.cleanDownloadName("Summer 2026 clip: V2, with \"North Harbour\" on the intro (cut 3).mp4"));
        assertEquals("what now.mp4", MainActivity.cleanDownloadName("what <now>?*|.mp4"));
    }
}
