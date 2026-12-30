"""The platform's legal documents, in each language it writes them.

The text of the terms of use, the privacy policy and the cookie policy as
of revisions 2 to 18 (``legal_documents.LEGAL_TEXT_UPDATES``), written for
the 2026-12-18 compliance review (grooveshop-django-api#1131): no
acceptance by browsing and no change "without notice" (ν. 2251/1994 art.
2; Directive 93/13/EEC Annex 1(j)), every item of GDPR art. 13, the
ν. 3471/2006 art. 11(3) basis for messages to customers stated as the law
states it, and no consent by browsing or given "to the third party" in the
cookie policy (CJEU C-673/17 Planet49, C-40/17 Fashion ID). Revision 5
adds to the privacy policy what deleted data leave in the backups, 6 the
section on the checkout reminders, 7 the Authority's new address, 8 the
whole condition of art. 11(3), which asks for a chance to object at
collection too, 9 how long the email log is kept and 10 why, and 11 what an
order keeps of the visit it came from. Revision 12 adds to the terms of use
what YouTube asks of a site that shows its videos, and 13 states in them that
the legal guarantee lasts at least two years. Revision 14 adds to the privacy
policy what is kept of a Blog quiz the store gave points for, and 15 that a
newsletter may go to some of its subscribers, chosen by their purchases.
Revision 16 adds what is kept of an answer to a form of a page. Revision 17
adds the section on daily reading, and 18 says in its box's note that the
section also stays while the store keeps reading records.

``{site_host}`` and ``{store_name}`` are the seed's substitutions. A
``<div id="...">`` from ``legal_disclosures.GENERATED_BLOCKS`` is filled
in with the store's facts each time the page is read, so what the store
has switched on is never stated by hand.

Greek is the store's default language and the text the seed writes; the
English text is offered to a merchant whose page has an English
translation, through the admin's update review.
"""

from __future__ import annotations

# The server-log disclosure, in every language the platform writes it
# in. Kept apart from the documents for two readers: both privacy texts
# below end with it, and revision 1 of ``LEGAL_TEXT_UPDATES`` handed it to
# a merchant whose own text the platform must not rewrite.
#
# Every claim is a fact of the running platform, not boilerplate: the
# fields, the query-string drop and the token redaction are Traefik's
# access-log config and the Vector transform, and 14 days is
# VictoriaLogs' ``retentionPeriod``
# (``grooveshop-infrastructure/docs/logging.md``). Change one there and
# this text changes with it, as a new ``LEGAL_TEXT_UPDATES`` revision.
PRIVACY_SERVER_LOGS_SECTION: dict[str, str] = {
    "el": """<section id="server-logs"><h2>Αρχεία καταγραφής διακομιστή</h2>
<p>Κάθε φορά που επισκέπτεστε τον ιστότοπο {site_host}, το πρόγραμμα περιήγησής σας στέλνει αναγκαστικά ορισμένα τεχνικά στοιχεία, χωρίς τα οποία η σελίδα δεν μπορεί να σας εμφανιστεί. Για κάθε αίτημα καταγράφονται αυτόματα:</p>
<ul>
<li>η διεύθυνση IP της συσκευής σας και η χώρα από την οποία προέρχεται το αίτημα, όπως τις αναγνωρίζει το δίκτυο της Cloudflare,</li>
<li>η ημερομηνία και η ώρα του αιτήματος, ο χρόνος που χρειάστηκε για να εξυπηρετηθεί και ο κωδικός απόκρισης του διακομιστή,</li>
<li>η διεύθυνση (τομέας και διαδρομή) της σελίδας ή του αρχείου που ζητήθηκε, η μέθοδος και το πρωτόκολλο του αιτήματος και το μέγεθος του αιτήματος και της απάντησης,</li>
<li>η ταυτότητα του προγράμματος περιήγησης και της συσκευής όπως τη δηλώνει το ίδιο το πρόγραμμα (user agent) και ένας κωδικός που εντοπίζει το αίτημα στο δίκτυο της Cloudflare.</li>
</ul>
<p>Δεν καταγράφονται οι παράμετροι της διεύθυνσης (ό,τι ακολουθεί το «?», όπως οι όροι αναζήτησης), τα cookies, τα στοιχεία σύνδεσης και η σελίδα από την οποία φτάσατε (Referer). Οι κωδικοί που περιέχουν ορισμένοι σύνδεσμοι, όπως οι σύνδεσμοι επαναφοράς κωδικού πρόσβασης, επιβεβαίωσης email ή εγγραφής, προβολής παραγγελίας επισκέπτη, διαγραφής από ενημερωτικά μηνύματα, ανάκτησης καλαθιού και λήψης αντιγράφου δεδομένων, αντικαθίστανται πριν από την αποθήκευση. Σε ορισμένες περιπτώσεις η διεύθυνση IP εμφανίζεται και στα αρχεία λειτουργίας των εφαρμογών του ιστοτόπου, για παράδειγμα όταν καταγράφεται ένα σφάλμα ή ένα συμβάν ασφαλείας· για αυτά ισχύουν οι ίδιοι σκοποί και η ίδια διάρκεια τήρησης.</p>
<p><strong>Σκοπός και νομική βάση.</strong> Τα στοιχεία αυτά χρησιμοποιούνται αποκλειστικά για την ασφάλεια του ιστοτόπου και των συστημάτων που τον υποστηρίζουν (τον εντοπισμό και την αντιμετώπιση επιθέσεων, καταχρήσεων και απόπειρων μη εξουσιοδοτημένης πρόσβασης) και για τη διερεύνηση και τη διόρθωση τεχνικών σφαλμάτων. Η νομική βάση είναι το έννομο συμφέρον να παραμένουν ο ιστότοπος και η πλατφόρμα στην οποία λειτουργεί ασφαλή και διαθέσιμα (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ, βλ. και την αιτιολογική σκέψη 49). Τα στοιχεία δεν χρησιμοποιούνται για διαφήμιση ούτε για τη δημιουργία προφίλ.</p>
<p><strong>Διάρκεια τήρησης.</strong> Τα αρχεία καταγραφής διαγράφονται αυτόματα 14 ημέρες μετά την καταγραφή τους.</p>
<p><strong>Αποδέκτες.</strong> Το {store_name} λειτουργεί στην πλατφόρμα ηλεκτρονικού εμπορίου GrooveShop. Ο πάροχος της πλατφόρμας φιλοξενεί τον ιστότοπο και τηρεί τα αρχεία καταγραφής, στα οποία έχει πρόσβαση μόνο το εξουσιοδοτημένο τεχνικό του προσωπικό. Τα αρχεία αποθηκεύονται σε διακομιστές της Hetzner Online GmbH στη Γερμανία. Η κίνηση προς τον ιστότοπο, ολόκληρη ή μέρος της (για παράδειγμα οι εικόνες), διέρχεται από το δίκτυο της Cloudflare, Inc. (ΗΠΑ), η οποία επεξεργάζεται τα στοιχεία του αιτήματος για να το παραδώσει και για να προστατεύει τον ιστότοπο από επιθέσεις. Η διαβίβαση προς τις ΗΠΑ στηρίζεται στην απόφαση επάρκειας της Ευρωπαϊκής Επιτροπής για το Πλαίσιο Προστασίας Δεδομένων ΕΕ-ΗΠΑ (EU-U.S. Data Privacy Framework) και σε τυποποιημένες συμβατικές ρήτρες. Στοιχεία από τα αρχεία καταγραφής μπορεί να δοθούν σε δημόσιες αρχές μόνο όταν το επιβάλλει ο νόμος.</p>
<p><strong>Τα δικαιώματά σας.</strong> Μπορείτε να ζητήσετε πρόσβαση στα στοιχεία αυτά, τη διαγραφή τους ή τον περιορισμό της επεξεργασίας τους, καθώς και πληροφορίες για τη στάθμιση του έννομου συμφέροντος στην οποία στηρίζεται η επεξεργασία, μέσω της σελίδας επικοινωνίας του καταστήματος. Τα αρχεία δεν είναι οργανωμένα ανά πρόσωπο, οπότε για να βρεθούν οι εγγραφές που σας αφορούν χρειάζονται η διεύθυνση IP σας και το χρονικό διάστημα της επίσκεψής σας· εγγραφές παλαιότερες των 14 ημερών έχουν ήδη διαγραφεί. Έχετε επίσης το δικαίωμα να υποβάλετε καταγγελία στην Αρχή Προστασίας Δεδομένων Προσωπικού Χαρακτήρα (www.dpa.gr).</p>
<p><strong>Δικαίωμα εναντίωσης.</strong> Έχετε δικαίωμα να αντιταχθείτε ανά πάσα στιγμή, για λόγους που σχετίζονται με την ιδιαίτερη κατάστασή σας, στην επεξεργασία αυτή, επειδή βασίζεται σε έννομο συμφέρον (άρθρο 21 ΓΚΠΔ). Τότε η επεξεργασία των δεδομένων σας σταματά, εκτός αν αποδειχθούν επιτακτικοί και νόμιμοι λόγοι που υπερισχύουν των συμφερόντων, των δικαιωμάτων και των ελευθεριών σας ή αν τα δεδομένα είναι απαραίτητα για τη θεμελίωση, την άσκηση ή την υποστήριξη νομικών αξιώσεων.</p></section>
""",
    "en": """<section id="server-logs"><h2>Server logs</h2>
<p>Every time you visit {site_host}, your browser necessarily sends some technical information, without which the page cannot be shown to you. For every request the following is recorded automatically:</p>
<ul>
<li>your device's IP address and the country the request comes from, as identified by the Cloudflare network,</li>
<li>the date and time of the request, how long it took to serve and the status code the server answered with,</li>
<li>the address (domain and path) of the page or file requested, the request method and protocol, and the size of the request and of the response,</li>
<li>the browser and device identification your browser declares about itself (the user agent), and a code that locates the request in the Cloudflare network.</li>
</ul>
<p>The parameters of the address (everything after the "?", such as search terms), cookies, sign-in credentials and the page you came from (the Referer) are not recorded. The codes that some links carry, such as links to reset a password, confirm an email address or a subscription, view a guest order, unsubscribe from emails, recover a basket or download a copy of your data, are replaced before anything is stored. In some cases the IP address also appears in the operational logs of the site's applications, for example when an error or a security event is recorded; the same purposes and the same retention period apply to them.</p>
<p><strong>Purpose and legal basis.</strong> This information is used only to keep the site and the systems behind it secure (detecting and stopping attacks, abuse and attempts at unauthorised access) and to investigate and fix technical faults. The legal basis is the legitimate interest in keeping the site, and the platform it runs on, secure and available (Article 6(1)(f) GDPR; see also Recital 49). It is not used for advertising or for profiling.</p>
<p><strong>How long it is kept.</strong> Server logs are deleted automatically 14 days after they are recorded.</p>
<p><strong>Recipients.</strong> {store_name} runs on the GrooveShop e-commerce platform. The platform's provider hosts the site and keeps the server logs, which only its authorised technical staff can access. The logs are stored on servers of Hetzner Online GmbH in Germany. All or part of the traffic to the site (images, for example) passes through the network of Cloudflare, Inc. (USA), which processes the request data to deliver it and to protect the site from attacks. Transfers to the United States rely on the European Commission's adequacy decision for the EU-U.S. Data Privacy Framework and on standard contractual clauses. Information from the logs may be given to public authorities only where the law requires it.</p>
<p><strong>Your rights.</strong> You can ask for access to this information, for its erasure or for its processing to be restricted, and for information about the legitimate-interest assessment the processing relies on, through the store's contact page. The logs are not organised by person, so finding the entries about you needs your IP address and the time of your visit; entries older than 14 days have already been deleted. You also have the right to lodge a complaint with the Hellenic Data Protection Authority (www.dpa.gr).</p>
<p><strong>Right to object.</strong> You have the right to object at any time, on grounds relating to your particular situation, to this processing, because it is based on legitimate interest (Article 21 GDPR). Your data is then no longer processed, unless compelling legitimate grounds are demonstrated that override your interests, rights and freedoms, or the data is needed for the establishment, exercise or defence of legal claims.</p></section>
""",
}


# What happens to deleted data in the platform's off-site backups: the
# closing paragraph of the privacy policy's retention section, added as
# revision 5 of ``LEGAL_TEXT_UPDATES`` (grooveshop-django-api#1163).
#
# The facts are grooveshop-infrastructure's
# (``grooveshop-infrastructure/docs/backups.md`` and the off-site backup
# manifest it names): every volume that holds store data is a
# LUKS-encrypted Longhorn volume, backed up to Cloudflare R2 in the EU
# jurisdiction (the Cloudflare row of
# ``legal_disclosures.PLATFORM_RECIPIENTS``) with 7 daily and 4 weekly
# restore points. Five weeks, not four: a deleted row lives on in the
# database dumps for 7 days (``DATABASE_DUMP_RETENTION_DAYS``, which
# ``cleanup_old_backups`` applies to every dump on the volume), so the
# weekly restore point taken up to 6 days after the deletion still holds
# it, and that point is kept 4 weeks. Change any of these and this text
# changes with it, as a new ``LEGAL_TEXT_UPDATES`` revision.
PRIVACY_BACKUPS_RETENTION: dict[str, str] = {
    "el": "<p>Τα δεδομένα που διαγράφονται παραμένουν, για διάστημα έως πέντε εβδομάδων περίπου, στα κρυπτογραφημένα αντίγραφα ασφαλείας που τηρεί ο πάροχος της πλατφόρμας για την αποκατάσταση του ιστοτόπου και των δεδομένων του σε περίπτωση βλάβης, και στη συνέχεια διαγράφονται αυτόματα μαζί με τα αντίγραφα αυτά.</p>",
    "en": "<p>Data that are deleted remain, for up to about five weeks, in the encrypted backup copies the platform's provider keeps to restore the site and its data after a failure, and are then deleted automatically along with those copies.</p>",
}

# The right to complain, which closes the rights section. The address is the
# Authority's own (dpa.gr, contact page, read on 2026-12-22): it moved from
# Kifisias 1-3 to Marousi.
PRIVACY_COMPLAINTS: dict[str, str] = {
    "el": "<p>Έχετε επίσης δικαίωμα να υποβάλετε καταγγελία στην Αρχή Προστασίας Δεδομένων Προσωπικού Χαρακτήρα (Νεαπόλεως 1Α-3, 151 23 Μαρούσι, www.dpa.gr).</p>",
    "en": "<p>You also have the right to lodge a complaint with the Hellenic Data Protection Authority (Neapoleos 1A-3, 151 23 Marousi, www.dpa.gr).</p>",
}

# The email log, in the retention list. Its number of days is a store setting,
# so the sentence is a generated block (``legal_disclosures``). Its note tells
# the merchant what the page says there.
PRIVACY_EMAIL_LOG: dict[str, str] = {
    "el": '<li><div id="email-log">Το αρχείο των email που σας στέλνει το κατάστημα (για κάθε email το είδος, το θέμα και η γλώσσα του, πότε στάλθηκε και αν παραδόθηκε, με τη διεύθυνσή σας σε μερικώς κρυμμένη και σε κατακερματισμένη (hashed) μορφή, χωρίς το κείμενο του email): για όσες ημέρες ορίζουν οι ρυθμίσεις του καταστήματος. Ο αριθμός τους συμπληρώνεται εδώ αυτόματα.</div></li>',
    "en": '<li><div id="email-log">The log of the emails the store sends you (for each one its type, subject and language, when it was sent and whether it was delivered, with your address in a partly hidden and in a hashed form, without the text of the email): for the days the store\'s settings say. Their number is filled in here automatically.</div></li>',
}

# Why the email log is kept, among the purposes (GDPR art. 13(1)(c) and (d)).
# Each purpose is what the code does with a row (``emails.log``,
# ``emails.events``): its status and reason, the provider's answer, and the
# hash by which a bounce or a spam complaint stops the mail that follows. That
# hold (``EmailSuppression``) outlives the log: no sweep deletes it, and its
# removal leaves the hash and the time (``EmailSuppressionRemoval``).
PRIVACY_EMAIL_LOG_PURPOSE: dict[str, str] = {
    "el": "<li><strong>Αρχείο των email που σας στέλνει το κατάστημα</strong>: ποιο είδος email σας στάλθηκε, πότε και με ποιο αποτέλεσμα, με τη διεύθυνσή σας σε μερικώς κρυμμένη και σε κατακερματισμένη (hashed) μορφή. Το τηρούμε για να μπορούμε να δείξουμε ότι ένα μήνυμα στάλθηκε ή γιατί δεν στάλθηκε, για να εντοπίζουμε βλάβες στην παράδοση και για να σταματάμε μηνύματα που μια διεύθυνση δεν δέχεται ή δηλώνει ανεπιθύμητα: το έννομο συμφέρον μας για αξιόπιστη αποστολή που μπορεί να αποδειχθεί (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ). Όταν σταματάμε τα μηνύματα προς μια διεύθυνση, κρατάμε την ίδια μορφή της και τον λόγο και μετά τη διαγραφή του αρχείου, μέχρι να αρθεί ο αποκλεισμός. Μετά κρατάμε μόνο την κατακερματισμένη μορφή και πότε άρθηκε, για να μην επανέλθει από παλαιότερη ειδοποίηση.</li>",
    "en": "<li><strong>The log of the emails the store sends you</strong>: which type of email was sent to you, when and with what result, with your address in a partly hidden and in a hashed form. We keep it to be able to show that a message was sent or why it was not, to find delivery faults, and to stop messages that an address does not accept or reports as spam: our legitimate interest in reliable sending that can be proven (Article 6(1)(f) GDPR). When we stop messages to an address, we keep the same form of it and the reason after the log is deleted too, until the block is lifted. After that we keep only the hashed form and when it was lifted, so that an older report does not bring the block back.</li>",
}

# What an order keeps of the visit it came from, among the categories. First,
# with no consent asked, the channel (``OrderAttribution``, ``CartAttribution``:
# the referrer's host alone, the landing page without its query, no click id's
# value). The storefront holds it in the tab's session storage until a cart or
# an order takes it, and an erasure clears the buyer from the order and leaves
# the channel, some of whose words are the link's and may say anything. Then
# the contexts the storefront sends only with the cookie consent
# (``Order.PERSONAL_METADATA``: ``meta``, ``ga4`` and ``google_ads``, the click
# id staff can see and export among them).
PRIVACY_ORDER_ATTRIBUTION: dict[str, str] = {
    "el": "<li>Για κάθε καλάθι και παραγγελία, από πού ήρθατε στο κατάστημα: το κανάλι (για παράδειγμα μηχανή αναζήτησης, κοινωνικό δίκτυο ή διαφήμιση), το μέσο και η καμπάνια, ο ιστότοπος που σας έφερε και η σελίδα στην οποία φτάσατε. Μέχρι τότε κρατιούνται μόνο στην καρτέλα του προγράμματος περιήγησής σας. Τα χρησιμοποιούμε για να ξέρουμε ποια κανάλια φέρνουν παραγγελίες: το έννομο συμφέρον μας να γνωρίζουμε τι αποδίδει στην προβολή του καταστήματος (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ). Τηρούνται όσο το καλάθι ή η παραγγελία. Όταν τα προσωπικά σας στοιχεία διαγράφονται από μια παραγγελία, αφαιρούνται το όνομα, τα στοιχεία επικοινωνίας και η διεύθυνση αποστολής σας, ενώ το από πού ήρθατε μένει όπως καταγράφηκε. Ό,τι προέρχεται από τον σύνδεσμο που ανοίξατε, όπως η καμπάνια, μπορεί να περιέχει και κάτι που σας προσδιορίζει. Έχετε δικαίωμα να αντιταχθείτε, για λόγους που σχετίζονται με την ιδιαίτερη κατάστασή σας (άρθρο 21 ΓΚΠΔ).</li><li>Αν έχετε δεχθεί τα cookies στατιστικών ή διαφήμισης, στοιχεία που συνδέουν την αγορά σας με την επίσκεψή σας: το αναγνωριστικό του κλικ σας σε διαφήμιση, τα αναγνωριστικά που δίνουν στη συσκευή σας οι υπηρεσίες στατιστικών και διαφήμισης, η διεύθυνση IP και η ταυτότητα του προγράμματος περιήγησής σας (user agent). Τηρούνται μαζί με την παραγγελία σας, για να μετράμε ποιες επισκέψεις και διαφημίσεις φέρνουν αγορές.</li>",
    "en": "<li>For every cart and order, where you came to the store from: the channel (for example a search engine, a social network or an ad), the medium and the campaign, the website that brought you and the page you arrived at. Until then they are kept only in your browser's tab. We use them to know which channels bring orders: our legitimate interest in knowing what works in promoting the store (Article 6(1)(f) GDPR). They are kept as long as the cart or the order. When your personal details are erased from an order, your name, contact details and delivery address are removed, while where you came from stays as it was recorded. What comes from the link you opened, such as the campaign, may contain something that identifies you. You have the right to object, on grounds relating to your particular situation (Article 21 GDPR).</li><li>If you have accepted statistics or advertising cookies, details that link your purchase to your visit: the identifier of your click on an ad, the identifiers the statistics and advertising services give your device, your IP address and the identification of your browser (user agent). They are kept with your order, to measure which visits and ads lead to purchases.</li>",
}

# Messages to customers without their prior consent, among the purposes: the
# whole condition of ν. 3471/2006 art. 11(3), as ν. 4070/2012 art. 172(1)
# replaced it (``docs/order/emails-and-notifications.md``, section 6.8,
# quotes it). It states what the law asks, not where the store asks it.
PRIVACY_CUSTOMER_MESSAGES: dict[str, str] = {
    "el": "<li><strong>Μηνύματα σε πελάτες για παρόμοια προϊόντα</strong>: τη διεύθυνση email που αποκτήσαμε νομίμως στο πλαίσιο της πώλησης προϊόντων σε εσάς μπορούμε να τη χρησιμοποιούμε για την απευθείας προώθηση παρόμοιων προϊόντων ή υπηρεσιών του καταστήματος, ακόμη και χωρίς προηγούμενη συγκατάθεσή σας (άρθρο 11 παρ. 3 ν. 3471/2006), υπό την προϋπόθεση που θέτει η ίδια διάταξη: να σας παρέχεται κατά τρόπο σαφή και ευδιάκριτο η δυνατότητα να αντιτάσσεστε, με εύκολο τρόπο και δωρεάν, στη συλλογή και τη χρησιμοποίηση της διεύθυνσής σας, και αυτό τόσο κατά τη συλλογή της όσο και σε κάθε μήνυμα.</li>",
    "en": "<li><strong>Messages to customers about similar products</strong>: the email address we lawfully obtained in the context of selling products to you may be used for the direct marketing of similar products or services of the store, even without your prior consent (Article 11(3) of Greek Law 3471/2006), on the condition that provision sets: that you are given, clearly and distinctly, the opportunity to object, free of charge and in an easy manner, to the collection of your address and to such use of it, both when it is collected and in every message.</li>",
}

# The videos, closing the terms' section on the use of the site. YouTube's
# developer policies (III.A.1,
# https://developers.google.com/youtube/terms/developer-policies): "API
# Clients must display a link to YouTube's Terms of Service
# (https://www.youtube.com/t/terms), and they must also state in their own
# terms of use that, by using those API Clients, users are agreeing to be
# bound by the YouTube Terms of Service." It names the use of the videos, not
# of the site: the terms say that browsing binds a visitor to no term, and no
# player loads until the visitor plays a video. Every store has it, as one
# without a video can add one any day, and it says "may".
TERMS_YOUTUBE_VIDEOS: dict[str, str] = {
    "el": '<p>Σελίδες του ιστοτόπου μπορεί να δείχνουν βίντεο του YouTube, μέσω των υπηρεσιών YouTube API Services. Χρησιμοποιώντας τα βίντεο αυτά, συμφωνείτε ότι δεσμεύεστε από τους <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">Όρους Παροχής Υπηρεσιών του YouTube</a>.</p>',
    "en": '<p>Pages of the site may show YouTube videos, through YouTube API Services. By using these videos, you agree to be bound by the <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">YouTube Terms of Service</a>.</p>',
}

# The legal guarantee, opening the terms' section on it. The seller answers
# for any lack of conformity that exists at delivery and shows within two years
# of it (ΑΚ 534 ff. and 554 for all movables, second-hand ones included: ν.
# 4967/2022 art. 63 made any agreement against them void for a consumer). The
# directive lets a Member State allow a shorter period for second-hand goods
# (2019/771 art. 10(6)); Greece does not, so the terms state no exception.
TERMS_LEGAL_GUARANTEE: dict[str, str] = {
    "el": "<p>Για όλα τα προϊόντα ισχύει η νόμιμη εγγύηση συμμόρφωσης: ο πωλητής ευθύνεται για κάθε έλλειψη συμμόρφωσης που υπάρχει κατά την παράδοση και εμφανίζεται μέσα σε τουλάχιστον δύο χρόνια από αυτήν. Τυχόν εμπορική εγγύηση του κατασκευαστή ή του πωλητή ισχύει επιπλέον αυτής και δεν την περιορίζει.</p>",
    "en": "<p>The legal guarantee of conformity applies to every product: the seller is liable for any lack of conformity that exists at delivery and shows within at least two years of it. Any commercial guarantee of the manufacturer or the seller applies in addition to it and does not limit it.</p>",
}


TITLES: dict[str, dict[str, str]] = {
    "terms": {"el": "Όροι Χρήσης", "en": "Terms of Use"},
    "privacy": {"el": "Πολιτική Απορρήτου", "en": "Privacy Policy"},
    "cookies": {"el": "Πολιτική Cookies", "en": "Cookie Policy"},
}

#: What a generated block says to the merchant in the editor; never served.
_BLOCK_NOTE = {
    "el": (
        "Το περιεχόμενο αυτού του πλαισίου συμπληρώνεται αυτόματα από τις "
        "ρυθμίσεις του καταστήματος κάθε φορά που εμφανίζεται η σελίδα. "
        "Μην το αφαιρέσετε."
    ),
    "en": (
        "This box is filled in automatically from the store's settings "
        "each time the page is shown. Do not remove it."
    ),
}


def _block(block: str, language: str) -> str:
    return f'<div id="{block}"><p>{_BLOCK_NOTE[language]}</p></div>'


# The section on the checkout reminders, in every language the platform
# writes it in: a marker alone, since the whole section, its heading
# included, is there only while the store sends reminders
# (``legal_disclosures``). Its note says so, or a merchant whose store sends
# none would see a box in the editor and nothing on the page.
PRIVACY_CHECKOUT_REMINDERS: dict[str, str] = {
    "el": '<div id="checkout-reminders"><p>Όσο το κατάστημα στέλνει υπενθυμίσεις σε όσους φεύγουν από την ολοκλήρωση αγοράς χωρίς να παραγγείλουν, στη θέση αυτού του πλαισίου εμφανίζεται αυτόματα η ενότητα που τις περιγράφει. Όσο δεν στέλνει, δεν εμφανίζεται τίποτα. Μην το αφαιρέσετε.</p></div>',
    "en": '<div id="checkout-reminders"><p>While the store sends reminders to shoppers who leave the checkout without ordering, the section that describes them appears automatically in place of this box. While it sends none, nothing appears. Do not remove it.</p></div>',
}

# What is kept of a blog post's quiz that earned points (``blog.quiz``).
# Plain text, not a generated block: it says when it applies, and it stays
# true once the store stops giving points, while the records last.
PRIVACY_QUIZ_REWARDS: dict[str, str] = {
    "el": '<section id="quiz-rewards"><h2>Πόντοι για τα κουίζ του Blog</h2><p>Όταν το κατάστημα δίνει πόντους επιβράβευσης για τα κουίζ του Blog του, μπορείτε να κερδίσετε πόντους ολοκληρώνοντας το κουίζ ενός άρθρου ενώ είστε συνδεδεμένοι στον λογαριασμό σας, μία φορά για κάθε άρθρο. Νομική βάση είναι η εκτέλεση της σύμβασης, δηλαδή του προγράμματος επιβράβευσης στο οποίο συμμετέχετε (άρθρο 6 παρ. 1 στοιχ. β΄ ΓΚΠΔ).</p><p><strong>Τι τηρείται.</strong> Για κάθε κουίζ για το οποίο πήρατε πόντους, το κατάστημα καταγράφει το άρθρο, την ημέρα και ώρα και τους πόντους. Οι απαντήσεις σας δεν στέλνονται στο κατάστημα.</p><p><strong>Για πόσο τηρείται.</strong> Αν διαγραφεί ο λογαριασμός σας, η καταγραφή αυτή και οι πόντοι σας διαγράφονται μαζί του. Αν το κατάστημα διαγράψει το άρθρο, διαγράφεται η καταγραφή αυτή, ενώ οι πόντοι μένουν στο ιστορικό της επιβράβευσής σας.</p></section>',
    "en": '<section id="quiz-rewards"><h2>Points for Blog quizzes</h2><p>When the store gives loyalty points for the quizzes of its Blog, you can earn points by finishing the quiz of a post while signed in to your account, once for each post. The legal basis is the performance of the contract, that is of the loyalty programme you take part in (Article 6(1)(b) GDPR).</p><p><strong>What is kept.</strong> For each quiz you were given points for, the store records the post, the day and time and the points. Your answers are not sent to the store.</p><p><strong>How long it is kept.</strong> If your account is deleted, this record and your points are deleted with it. If the store deletes the post, this record is deleted, while the points stay in your loyalty history.</p></section>',
}


TERMS: dict[str, str] = {
    "el": f"""
<section id="seller"><h2>Ο πωλητής</h2><p>Ο ιστότοπος {{site_host}} είναι το ηλεκτρονικό κατάστημα {{store_name}}. Πωλητής, με τον οποίο συνάπτετε τη σύμβαση όταν υποβάλλετε παραγγελία, είναι:</p>{_block("store-identity", "el")}</section>
<section id="scope"><h2>Πεδίο εφαρμογής</h2><p>Οι παρόντες όροι διέπουν τις αγορές προϊόντων από το κατάστημα μέσω του ιστοτόπου {{site_host}}. Αν είστε καταναλωτής, ισχύουν επιπλέον οι διατάξεις για την προστασία του καταναλωτή, οι οποίες υπερισχύουν κάθε όρου που θα ήταν λιγότερο ευνοϊκός για εσάς.</p></section>
<section id="acceptance"><h2>Σύναψη της σύμβασης</h2><p>Η περιήγηση στον ιστότοπο δεν σας δεσμεύει με κανέναν όρο. Η σύμβαση πώλησης συνάπτεται όταν υποβάλλετε την παραγγελία σας, και με την υποβολή της αποδέχεστε τους παρόντες όρους, όπως ισχύουν εκείνη τη στιγμή. Μόλις λάβουμε την παραγγελία, σας στέλνουμε επιβεβαίωση με email, με συνημμένους τους όρους αυτούς και το υπόδειγμα εντύπου υπαναχώρησης.</p></section>
<section id="prices"><h2>Τιμές και πληρωμή</h2><p>Οι τιμές των προϊόντων περιλαμβάνουν ΦΠΑ. Τα έξοδα αποστολής και τυχόν έξοδα του τρόπου πληρωμής εμφανίζονται πριν από την υποβολή της παραγγελίας και περιλαμβάνονται στο συνολικό ποσό που πληρώνετε.</p></section>
<section id="withdrawal"><h2>Δικαίωμα υπαναχώρησης</h2><p>Ως καταναλωτής, έχετε δικαίωμα να υπαναχωρήσετε από την αγορά χωρίς να δώσετε οποιαδήποτε εξήγηση, εντός προθεσμίας τουλάχιστον 14 ημερών από την παραλαβή των προϊόντων, εκτός από τις περιπτώσεις που εξαιρεί ο νόμος, όπως τα σφραγισμένα προϊόντα που αποσφραγίστηκαν μετά την παράδοση και δεν είναι κατάλληλα για επιστροφή για λόγους προστασίας της υγείας ή υγιεινής. Η προθεσμία που ισχύει για την παραγγελία σας, οι όροι της υπαναχώρησης και το υπόδειγμα εντύπου υπαναχώρησης σας αποστέλλονται με την επιβεβαίωση της παραγγελίας. Μπορείτε να υπαναχωρήσετε και ηλεκτρονικά, με τον σύνδεσμο «Υπαναχώρηση από τη σύμβαση εδώ» στο κάτω μέρος κάθε σελίδας του καταστήματος.</p></section>
<section id="guarantee"><h2>Νόμιμη εγγύηση</h2>{TERMS_LEGAL_GUARANTEE["el"]}</section>
<section id="modifications"><h2>Αλλαγές των όρων</h2><p>Μπορούμε να αλλάξουμε τους παρόντες όρους για το μέλλον, δημοσιεύοντας τη νέα τους μορφή σε αυτή τη σελίδα, με την ημερομηνία της τελευταίας ενημέρωσης. Μια αλλαγή δεν αφορά παραγγελίες που έχουν ήδη υποβληθεί: κάθε παραγγελία διέπεται από τους όρους που ίσχυαν όταν την υποβάλατε, το κείμενο των οποίων λάβατε με την επιβεβαίωσή της.</p></section>
<section id="user-obligations"><h2>Χρήση του ιστοτόπου</h2><p>Κατά τη χρήση του ιστοτόπου οφείλετε να τηρείτε τον νόμο και να μην προκαλείτε βλάβη στον ιστότοπο ή σε άλλους χρήστες, για παράδειγμα με απόπειρες μη εξουσιοδοτημένης πρόσβασης ή με την καταχώριση στοιχείων τρίτων χωρίς δικαίωμα.</p>{TERMS_YOUTUBE_VIDEOS["el"]}</section>
<section id="applicable-law"><h2>Εφαρμοστέο δίκαιο</h2><p>Οι παρόντες όροι διέπονται από το δίκαιο της χώρας στην οποία είναι εγκατεστημένος ο πωλητής, με την επιφύλαξη των αναγκαστικού δικαίου διατάξεων προστασίας του καταναλωτή της χώρας της συνήθους διαμονής του (Κανονισμός (ΕΚ) 593/2008, άρθρο 6). Αν κάποιος όρος κριθεί άκυρος, οι υπόλοιποι εξακολουθούν να ισχύουν.</p></section>
<section id="jurisdiction"><h2>Επίλυση διαφορών</h2><p>Για κάθε παράπονο ή διαφορά μπορείτε να επικοινωνήσετε πρώτα με το κατάστημα, ώστε να βρεθεί φιλική λύση. Μπορείτε επίσης να απευθυνθείτε στον Συνήγορο του Καταναλωτή (www.synigoroskatanaloti.gr), φορέα εξωδικαστικής επίλυσης καταναλωτικών διαφορών.</p><p>Ως προς τη δικαιοδοσία, ο καταναλωτής μπορεί να στραφεί κατά του πωλητή είτε στα δικαστήρια του κράτους μέλους στο οποίο εδρεύει ο πωλητής είτε στα δικαστήρια του τόπου της κατοικίας του ιδίου του καταναλωτή. Αντιθέτως, ο πωλητής μπορεί να στραφεί κατά του καταναλωτή <strong>μόνο</strong> στα δικαστήρια του κράτους μέλους στο οποίο κατοικεί ο καταναλωτής (Κανονισμός (ΕΕ) 1215/2012, άρθρα 17-19).</p></section>
""",
    "en": f"""
<section id="seller"><h2>The seller</h2><p>{{site_host}} is the online store of {{store_name}}. The seller, with whom you conclude the contract when you place an order, is:</p>{_block("store-identity", "en")}</section>
<section id="scope"><h2>Scope</h2><p>These terms govern purchases of products from the store through {{site_host}}. If you are a consumer, the rules that protect consumers also apply, and they prevail over any term that would be less favourable to you.</p></section>
<section id="acceptance"><h2>How the contract is made</h2><p>Browsing the site binds you to no term. The contract of sale is made when you place your order, and by placing it you accept these terms as they stand at that moment. Once we receive the order, we send you a confirmation by email, with these terms and the model withdrawal form attached.</p></section>
<section id="prices"><h2>Prices and payment</h2><p>Product prices include VAT. The shipping cost and any cost of the payment method are shown before you place the order and are included in the total you pay.</p></section>
<section id="withdrawal"><h2>Right of withdrawal</h2><p>As a consumer, you have the right to withdraw from the purchase without giving any reason, within at least 14 days of receiving the products, except in the cases the law excludes, such as sealed goods that were unsealed after delivery and are not suitable for return for health protection or hygiene reasons. The period that applies to your order, the conditions of withdrawal and the model withdrawal form are sent to you with the order confirmation. You can also withdraw online, with the "Withdraw from contract here" link at the foot of every page of the store.</p></section>
<section id="guarantee"><h2>Legal guarantee</h2>{TERMS_LEGAL_GUARANTEE["en"]}</section>
<section id="modifications"><h2>Changes to these terms</h2><p>We may change these terms for the future by publishing their new version on this page, with the date it was last updated. A change does not affect orders already placed: each order is governed by the terms in force when you placed it, whose text you received with its confirmation.</p></section>
<section id="user-obligations"><h2>Use of the site</h2><p>When you use the site you must comply with the law and must not harm the site or other users, for example by attempting unauthorised access or by entering other people's details without the right to do so.</p>{TERMS_YOUTUBE_VIDEOS["en"]}</section>
<section id="applicable-law"><h2>Applicable law</h2><p>These terms are governed by the law of the country where the seller is established, without prejudice to the mandatory consumer protection rules of the country where the consumer habitually resides (Regulation (EC) No 593/2008, Article 6). If a term is held invalid, the others remain in force.</p></section>
<section id="jurisdiction"><h2>Resolving disputes</h2><p>For any complaint or dispute you can first contact the store, so that an amicable solution is found. You can also turn to the Hellenic Consumer Ombudsman (www.synigoroskatanaloti.gr), a body for the out-of-court resolution of consumer disputes.</p><p>As to jurisdiction, a consumer may bring proceedings against the seller either in the courts of the Member State where the seller is established or in the courts of the place where the consumer is domiciled. The seller may bring proceedings against the consumer <strong>only</strong> in the courts of the Member State where the consumer is domiciled (Regulation (EU) No 1215/2012, Articles 17 to 19).</p></section>
""",
}

# Choosing whom of its subscribers a campaign goes to (``newsletter.part``).
# The consent to a newsletter was not asked for this, so it is not the basis:
# "The processing of personal data for direct marketing purposes may be regarded
# as carried out for a legitimate interest" (GDPR, recital 47). Article 21(2)
# gives the right to object at any time, profiling for such marketing included,
# and 21(4) wants it "presented clearly and separately from any other
# information": a paragraph of its own. The refusal it names is
# ``emails.models.MARKETING_WITHOUT_CONSENT``. It says every condition there is:
# one added to ``newsletter.part`` changes this text, as a new
# ``LEGAL_TEXT_UPDATES`` revision.
PRIVACY_NEWSLETTER_CHOICE: dict[str, str] = {
    "el": '<section id="newsletter-choice"><h2>Επιλογή των παραληπτών ενός newsletter</h2><p>Ένα ενημερωτικό μήνυμα (newsletter) μπορεί να στέλνεται μόνο σε μέρος όσων έχουν εγγραφεί, ανάλογα με τη γλώσσα τους και με τις αγορές τους από το κατάστημα: αν έχουν αγοράσει, πότε αγόρασαν τελευταία φορά και από ποια κατηγορία προϊόντων. Έτσι λαμβάνετε λιγότερα μηνύματα που δεν σας αφορούν. Νομική βάση είναι το έννομο συμφέρον μας να απευθύνουμε κάθε μήνυμα σε όσους ενδιαφέρει (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ). Σε όποιον δεν έχει εγγραφεί δεν στέλνεται.</p><p><strong>Δικαίωμα εναντίωσης.</strong> Μπορείτε να αντιταχθείτε οποτεδήποτε, χωρίς να εξηγήσετε γιατί, στο να σας επιλέγουμε με βάση τις αγορές σας (άρθρο 21 παρ. 2 και 3 ΓΚΠΔ). Αν δηλώσετε, στην παραγγελία ή στη δημιουργία του λογαριασμού σας, ότι δεν θέλετε email για παρόμοια προϊόντα και προσφορές, δεν σας επιλέγουμε πια με βάση τις αγορές σας και λαμβάνετε μόνο τα ενημερωτικά μηνύματα που δεν στηρίζονται σε αυτές. Αν διαγραφείτε από τα ενημερωτικά μηνύματα, δεν λαμβάνετε κανένα. Μπορείτε επίσης να μας γράψετε στα στοιχεία επικοινωνίας του καταστήματος.</p></section>',
    "en": '<section id="newsletter-choice"><h2>Choosing who receives a newsletter</h2><p>A newsletter may be sent to only some of those who subscribed, by their language and by their purchases from the store: whether they have bought, when they last bought and from which product category. This way you receive fewer messages that do not concern you. The legal basis is our legitimate interest in addressing each message to those it interests (Article 6(1)(f) GDPR). It is not sent to anyone who has not subscribed.</p><p><strong>Your right to object.</strong> You can object at any time, without saying why, to being chosen by your purchases (Article 21(2) and (3) GDPR). If you state, with an order or when you create your account, that you do not want emails about similar products and offers, we no longer choose you by your purchases and you receive only the newsletters that do not depend on them. If you unsubscribe from the newsletters, you receive none. You can also write to us at the store\'s contact details.</p></section>',
}

# Keep the marker next to the quiz with no extra line break. When rewards
# are off, even the whitespace of the text checkout hashes stays unchanged.
PRIVACY_READING_STREAK: dict[str, str] = {
    "el": '<div id="reading-streak"><p>Όσο το κατάστημα δίνει πόντους για καθημερινή ανάγνωση ή κρατά ακόμη καταγραφές ανάγνωσης, στη θέση αυτού του πλαισίου εμφανίζεται αυτόματα η ενότητα που εξηγεί ποια στοιχεία κρατάμε, για πόσο και πότε εμφανίζεται το Badge στα σχόλια. Διαφορετικά δεν εμφανίζεται τίποτα. Μην το αφαιρέσετε.</p></div>',
    "en": '<div id="reading-streak"><p>While the store awards points for daily reading, or still keeps reading records, this box automatically shows a section explaining what we keep, for how long and when the badge appears beside comments. Otherwise nothing appears. Do not remove this box.</p></div>',
}

# The forms a store makes in the page builder (``forms``): what an answer keeps
# (``forms.models.FormAnswer``), why, and for how long. The days are a store
# setting, so that sentence is a generated block. Before a visitor sends a form
# the storefront shows its purpose, that period and a link to this page.
PRIVACY_PAGE_FORMS: dict[str, str] = {
    "el": '<section id="page-forms"><h2>Οι φόρμες στις σελίδες του καταστήματος</h2><p>Εκτός από τη φόρμα επικοινωνίας, την εγγραφή στο newsletter και την παραγγελία, κάποιες σελίδες μπορεί να έχουν και δική τους φόρμα, για παράδειγμα για να ζητήσετε μια προσφορά. Για αυτές τις φόρμες ισχύουν τα παρακάτω. Κάθε μία γράφει για ποιον σκοπό ζητά τα στοιχεία. Δεν είστε υποχρεωμένοι να τη συμπληρώσετε· χωρίς όσα σημειώνει ως υποχρεωτικά δεν μπορεί να σταλεί.</p><p><strong>Τι κρατάμε.</strong> Τις ερωτήσεις της φόρμας και τις απαντήσεις σας, τον σκοπό που γράφει, τη σελίδα και τη γλώσσα της, πότε τη στείλατε και, αν έχετε συνδεθεί, τον λογαριασμό σας. Μαζί με τις απαντήσεις σε αυτές τις φόρμες δεν κρατάμε τη διεύθυνση IP σας ούτε την ταυτότητα του προγράμματος περιήγησής σας. Οι απαντήσεις μπορεί να σταλούν και με email στο κατάστημα.</p><p><strong>Νομική βάση.</strong> Η εκτέλεση της σύμβασης, ή τα μέτρα που ζητάτε πριν από αυτήν, όταν η φόρμα αφορά παραγγελία ή προσφορά (άρθρο 6 παρ. 1 στοιχ. β΄ ΓΚΠΔ), αλλιώς το έννομο συμφέρον μας να ανταποκριθούμε στο αίτημά σας (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ).</p><div id="form-answers">Για πόσες ημέρες κρατιούνται οι απαντήσεις, όπως ορίζουν οι ρυθμίσεις του καταστήματος. Ο αριθμός τους συμπληρώνεται εδώ αυτόματα.</div><p>Αν το κατάστημα έλαβε και email με τις απαντήσεις, το κρατά για όσο χρειάζεται για να εξυπηρετηθεί το αίτημά σας και η τυχόν συνέχειά του.</p></section>',
    "en": '<section id="page-forms"><h2>The forms on the store\'s pages</h2><p>Apart from the contact form, the newsletter sign-up and the order, some pages may have a form of their own, for example to ask for an offer. The following is about these forms. Each one says for what purpose it asks for your details. You do not have to fill it in; without what it marks as required it cannot be sent.</p><p><strong>What we keep.</strong> The questions of the form and your answers, the purpose it states, the page and its language, when you sent it and, if you are signed in, your account. With the answers to these forms we keep neither your IP address nor the identification of your browser. The answers may also be sent to the store by email.</p><p><strong>Legal basis.</strong> Performance of the contract, or the steps you ask for before it, when the form concerns an order or an offer (Article 6(1)(b) GDPR), otherwise our legitimate interest in responding to your request (Article 6(1)(f) GDPR).</p><div id="form-answers">For how many days the answers are kept, as the store\'s settings say. Their number is filled in here automatically.</div><p>If the store also received an email with your answers, it keeps it for as long as needed to deal with your request and any follow-up.</p></section>',
}

PRIVACY: dict[str, str] = {
    "el": f"""
<section id="intro"><h2>Εισαγωγή</h2><p>Η παρούσα πολιτική εξηγεί ποια προσωπικά δεδομένα επεξεργάζεται το κατάστημα {{store_name}} όταν επισκέπτεστε τον ιστότοπο {{site_host}}, αγοράζετε ή επικοινωνείτε μαζί του, για ποιους σκοπούς και με ποια νομική βάση, σε ποιους τα διαβιβάζει, για πόσο τα τηρεί και ποια δικαιώματα έχετε, σύμφωνα με τον Γενικό Κανονισμό για την Προστασία Δεδομένων (ΕΕ) 2016/679 (ΓΚΠΔ).</p></section>
<section id="controller"><h2>Υπεύθυνος επεξεργασίας</h2><p>Υπεύθυνος επεξεργασίας είναι:</p>{_block("store-identity", "el")}<p>Για οποιοδήποτε θέμα αφορά τα δεδομένα σας μπορείτε να επικοινωνείτε στα παραπάνω στοιχεία ή μέσω της σελίδας επικοινωνίας του καταστήματος.</p>{_block("data-protection-officer", "el")}<p>Το κατάστημα λειτουργεί στην πλατφόρμα ηλεκτρονικού εμπορίου GrooveShop. Ο πάροχος της πλατφόρμας επεξεργάζεται τα δεδομένα για λογαριασμό του καταστήματος και μόνο σύμφωνα με τις εντολές του, ως εκτελών την επεξεργασία (άρθρο 28 ΓΚΠΔ).</p></section>
<section id="data-categories"><h2>Ποια δεδομένα επεξεργαζόμαστε</h2><ul><li>Στοιχεία ταυτότητας και επικοινωνίας: ονοματεπώνυμο, διεύθυνση email και τηλέφωνο.</li><li>Διευθύνσεις αποστολής και, αν ζητήσετε τιμολόγιο, τα στοιχεία τιμολόγησης (επωνυμία, ΑΦΜ, ΔΟΥ, δραστηριότητα, διεύθυνση).</li><li>Τα στοιχεία των παραγγελιών σας: προϊόντα, ποσά, τρόπος πληρωμής και αποστολής, επιστροφές και υπαναχωρήσεις. Τα στοιχεία της κάρτας σας δεν τα λαμβάνει το κατάστημα: τα καταχωρίζετε απευθείας στον πάροχο πληρωμών.</li><li>Αν δημιουργήσετε λογαριασμό, τα στοιχεία σύνδεσης (ο κωδικός πρόσβασης τηρείται μόνο σε μη αναστρέψιμη κρυπτογραφημένη μορφή) και, αν συνδεθείτε μέσω τρίτου παρόχου σύνδεσης, το όνομα και τη διεύθυνση email που αυτός μας διαβιβάζει.</li><li>Ό,τι μας γράφετε: τα μηνύματα της φόρμας επικοινωνίας και τα συνημμένα τους, τις αξιολογήσεις και τα σχόλιά σας.</li>{PRIVACY_ORDER_ATTRIBUTION["el"]}<li>Τεχνικά στοιχεία της επίσκεψής σας (βλ. «Αρχεία καταγραφής διακομιστή» παρακάτω) και, μόνο με τη συγκατάθεσή σας, στοιχεία από cookies και παρόμοιες τεχνολογίες (βλ. την Πολιτική Cookies).</li></ul></section>
<section id="purposes"><h2>Για ποιους σκοπούς και με ποια νομική βάση</h2><ul><li><strong>Εκτέλεση της παραγγελίας</strong> (επεξεργασία, πληρωμή, αποστολή, εξυπηρέτηση, επιστροφές, υπαναχωρήσεις και εγγυήσεις) και <strong>λογαριασμός πελάτη</strong>: εκτέλεση της σύμβασης (άρθρο 6 παρ. 1 στοιχ. β΄ ΓΚΠΔ).</li><li><strong>Έκδοση παραστατικών και τήρηση φορολογικών και λογιστικών αρχείων</strong>: συμμόρφωση με έννομη υποχρέωση (άρθρο 6 παρ. 1 στοιχ. γ΄ ΓΚΠΔ).</li><li><strong>Απάντηση στα μηνύματά σας</strong>: εκτέλεση της σύμβασης, όταν αφορούν παραγγελία, αλλιώς το έννομο συμφέρον μας να σας απαντήσουμε (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ).</li><li><strong>Ενημερωτικά μηνύματα (newsletter)</strong>: η συγκατάθεσή σας (άρθρο 6 παρ. 1 στοιχ. α΄ ΓΚΠΔ).</li>{PRIVACY_CUSTOMER_MESSAGES["el"]}<li><strong>Στατιστικά επισκεψιμότητας και διαφήμιση</strong>: μόνο με τη συγκατάθεσή σας (άρθρο 6 παρ. 1 στοιχ. α΄ ΓΚΠΔ και άρθρο 4 παρ. 5 ν. 3471/2006), όπως εξηγεί η Πολιτική Cookies.</li>{PRIVACY_EMAIL_LOG_PURPOSE["el"]}<li><strong>Ασφάλεια του ιστοτόπου</strong>: το έννομο συμφέρον μας, όπως εξηγείται στα «Αρχεία καταγραφής διακομιστή» παρακάτω.</li><li><strong>Θεμελίωση, άσκηση ή υπεράσπιση νομικών αξιώσεων</strong>: το έννομο συμφέρον μας (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ).</li></ul></section>
{PRIVACY_CHECKOUT_REMINDERS["el"]}
{PRIVACY_QUIZ_REWARDS["el"]}
{PRIVACY_READING_STREAK["el"]}{PRIVACY_NEWSLETTER_CHOICE["el"]}
{PRIVACY_PAGE_FORMS["el"]}
<section id="required-data"><h2>Ποια στοιχεία είναι υποχρεωτικά</h2><p>Τα στοιχεία που η φόρμα της παραγγελίας σημειώνει ως υποχρεωτικά είναι απαραίτητα για τη σύναψη και την εκτέλεση της σύμβασης: χωρίς αυτά δεν μπορούμε να εκτελέσουμε την παραγγελία σας. Η παροχή των υπόλοιπων είναι προαιρετική.</p></section>
<section id="recipients"><h2>Σε ποιους διαβιβάζονται τα δεδομένα</h2><p>Τα δεδομένα σας λαμβάνουν μόνο όσοι τα χρειάζονται για τους σκοπούς που περιγράφονται παραπάνω. Ο πίνακας ενημερώνεται αυτόματα όταν το κατάστημα ενεργοποιεί ή απενεργοποιεί μια υπηρεσία:</p>{_block("data-recipients", "el")}<p>Στοιχεία μπορεί επίσης να δοθούν σε δημόσιες αρχές, όταν το επιβάλλει ο νόμος, και στους νομικούς και λογιστικούς συμβούλους του καταστήματος, που δεσμεύονται από υποχρέωση εχεμύθειας.</p></section>
<section id="transfers"><h2>Διαβιβάσεις εκτός της Ευρωπαϊκής Ένωσης</h2><p>Όπου ο πίνακας σημειώνει διαβίβαση εκτός της ΕΕ, αυτή στηρίζεται σε απόφαση επάρκειας της Ευρωπαϊκής Επιτροπής (για τις ΗΠΑ, στο Πλαίσιο Προστασίας Δεδομένων ΕΕ-ΗΠΑ, για τους αποδέκτες που είναι πιστοποιημένοι σε αυτό) ή στις τυποποιημένες συμβατικές ρήτρες που έχει εγκρίνει η Επιτροπή (άρθρα 45 και 46 παρ. 2 στοιχ. γ΄ ΓΚΠΔ). Μπορείτε να ζητήσετε πληροφορίες για τις εγγυήσεις αυτές στα στοιχεία επικοινωνίας του καταστήματος.</p></section>
<section id="retention"><h2>Για πόσο τηρούνται τα δεδομένα</h2><ul><li>Τα στοιχεία των παραγγελιών και τα παραστατικά: για όσο ορίζει η φορολογική και η εμπορική νομοθεσία για την τήρηση βιβλίων και στοιχείων, και για όσο χρειάζεται για τη θεμελίωση, την άσκηση ή την υπεράσπιση νομικών αξιώσεων από την πώληση.</li><li>Ο λογαριασμός σας: μέχρι να ζητήσετε τη διαγραφή του.</li><li>Η εγγραφή στα ενημερωτικά μηνύματα: μέχρι να ανακαλέσετε τη συγκατάθεσή σας.</li><li>Τα μηνύματά σας προς το κατάστημα: για όσο χρειάζεται για να εξυπηρετηθεί το αίτημά σας και η τυχόν συνέχειά του.</li>{PRIVACY_EMAIL_LOG["el"]}<li>Τα αρχεία καταγραφής διακομιστή: 14 ημέρες, όπως εξηγείται παρακάτω.</li><li>Τα cookies: όσο αναφέρει η Πολιτική Cookies.</li></ul>{PRIVACY_BACKUPS_RETENTION["el"]}</section>
<section id="rights"><h2>Τα δικαιώματά σας</h2><p>Έχετε δικαίωμα πρόσβασης στα δεδομένα σας (άρθρο 15 ΓΚΠΔ), διόρθωσής τους (άρθρο 16), διαγραφής τους (άρθρο 17), περιορισμού της επεξεργασίας τους (άρθρο 18) και φορητότητάς τους (άρθρο 20), καθώς και δικαίωμα να αντιταχθείτε στην επεξεργασία που βασίζεται σε έννομο συμφέρον, για λόγους που σχετίζονται με την ιδιαίτερη κατάστασή σας, και οποτεδήποτε στην απευθείας προώθηση (άρθρο 21). Όπου η επεξεργασία βασίζεται στη συγκατάθεσή σας, μπορείτε να την ανακαλέσετε οποτεδήποτε, χωρίς να θίγεται η νομιμότητα της επεξεργασίας πριν από την ανάκληση. Για να ασκήσετε τα δικαιώματά σας, επικοινωνήστε με το κατάστημα στα στοιχεία που αναφέρονται παραπάνω.</p>{PRIVACY_COMPLAINTS["el"]}</section>
<section id="automated-decisions"><h2>Αυτοματοποιημένες αποφάσεις</h2><p>Το κατάστημα δεν λαμβάνει αποφάσεις που σας αφορούν αποκλειστικά με αυτοματοποιημένη επεξεργασία, συμπεριλαμβανομένης της κατάρτισης προφίλ, οι οποίες παράγουν έννομα αποτελέσματα για εσάς ή σας επηρεάζουν σημαντικά με παρόμοιο τρόπο (άρθρο 22 ΓΚΠΔ).</p></section>
<section id="changes"><h2>Αλλαγές της πολιτικής</h2><p>Αν αλλάξει η παρούσα πολιτική, η νέα της μορφή δημοσιεύεται σε αυτή τη σελίδα, με την ημερομηνία της τελευταίας ενημέρωσης.</p></section>
"""
    + PRIVACY_SERVER_LOGS_SECTION["el"],
    "en": f"""
<section id="intro"><h2>Introduction</h2><p>This policy explains which personal data {{store_name}} processes when you visit {{site_host}}, buy from the store or contact it, for which purposes and on which legal basis, to whom it discloses the data, how long it keeps them and what rights you have, under the General Data Protection Regulation (EU) 2016/679 (GDPR).</p></section>
<section id="controller"><h2>Controller</h2><p>The controller is:</p>{_block("store-identity", "en")}<p>For any matter about your data you can contact the store at the details above or through its contact page.</p>{_block("data-protection-officer", "en")}<p>The store runs on the GrooveShop e-commerce platform. The platform's provider processes the data on the store's behalf and only on its instructions, as its processor (Article 28 GDPR).</p></section>
<section id="data-categories"><h2>Which data we process</h2><ul><li>Identity and contact details: your name, email address and phone number.</li><li>Shipping addresses and, if you ask for an invoice, your billing details (company name, VAT number, tax office, business activity, address).</li><li>The details of your orders: products, amounts, payment and shipping method, returns and withdrawals. The store does not receive your card details: you enter them directly with the payment provider.</li><li>If you create an account, your sign-in details (the password is kept only in an irreversible, encrypted form) and, if you sign in through a third-party sign-in provider, the name and email address it sends us.</li><li>What you write to us: messages through the contact form and their attachments, your reviews and comments.</li>{PRIVACY_ORDER_ATTRIBUTION["en"]}<li>Technical details of your visit (see "Server logs" below) and, only with your consent, data from cookies and similar technologies (see the Cookie Policy).</li></ul></section>
<section id="purposes"><h2>Purposes and legal bases</h2><ul><li><strong>Carrying out your order</strong> (processing, payment, shipping, customer service, returns, withdrawals and guarantees) and <strong>your customer account</strong>: performance of the contract (Article 6(1)(b) GDPR).</li><li><strong>Issuing receipts and invoices and keeping tax and accounting records</strong>: compliance with a legal obligation (Article 6(1)(c) GDPR).</li><li><strong>Answering your messages</strong>: performance of the contract, when they concern an order, otherwise our legitimate interest in answering you (Article 6(1)(f) GDPR).</li><li><strong>Newsletters</strong>: your consent (Article 6(1)(a) GDPR).</li>{PRIVACY_CUSTOMER_MESSAGES["en"]}<li><strong>Visit statistics and advertising</strong>: only with your consent (Article 6(1)(a) GDPR and Article 4(5) of Greek Law 3471/2006), as the Cookie Policy explains.</li>{PRIVACY_EMAIL_LOG_PURPOSE["en"]}<li><strong>Security of the site</strong>: our legitimate interest, as explained under "Server logs" below.</li><li><strong>Establishing, exercising or defending legal claims</strong>: our legitimate interest (Article 6(1)(f) GDPR).</li></ul></section>
{PRIVACY_CHECKOUT_REMINDERS["en"]}
{PRIVACY_QUIZ_REWARDS["en"]}
{PRIVACY_READING_STREAK["en"]}{PRIVACY_NEWSLETTER_CHOICE["en"]}
{PRIVACY_PAGE_FORMS["en"]}
<section id="required-data"><h2>Which details are required</h2><p>The details the order form marks as required are necessary to conclude and perform the contract: without them we cannot carry out your order. Providing the others is optional.</p></section>
<section id="recipients"><h2>Who receives the data</h2><p>Your data are received only by those who need them for the purposes described above. The table is updated automatically when the store switches a service on or off:</p>{_block("data-recipients", "en")}<p>Data may also be given to public authorities where the law requires it, and to the store's legal and accounting advisers, who are bound by a duty of confidentiality.</p></section>
<section id="transfers"><h2>Transfers outside the European Union</h2><p>Where the table marks a transfer outside the EU, it relies on an adequacy decision of the European Commission (for the United States, the EU-U.S. Data Privacy Framework, for recipients certified under it) or on the standard contractual clauses adopted by the Commission (Articles 45 and 46(2)(c) GDPR). You can ask for information about these safeguards at the store's contact details.</p></section>
<section id="retention"><h2>How long the data are kept</h2><ul><li>Order details and receipts or invoices: for as long as tax and commercial law requires books and records to be kept, and as long as needed to establish, exercise or defend legal claims arising from the sale.</li><li>Your account: until you ask for it to be deleted.</li><li>Your newsletter subscription: until you withdraw your consent.</li><li>Your messages to the store: as long as needed to deal with your request and any follow-up.</li>{PRIVACY_EMAIL_LOG["en"]}<li>Server logs: 14 days, as explained below.</li><li>Cookies: as stated in the Cookie Policy.</li></ul>{PRIVACY_BACKUPS_RETENTION["en"]}</section>
<section id="rights"><h2>Your rights</h2><p>You have the right of access to your data (Article 15 GDPR), to rectification (Article 16), to erasure (Article 17), to restriction of processing (Article 18) and to data portability (Article 20), and the right to object to processing based on legitimate interest, on grounds relating to your particular situation, and at any time to direct marketing (Article 21). Where processing is based on your consent, you can withdraw it at any time, without affecting the lawfulness of the processing before the withdrawal. To exercise your rights, contact the store at the details given above.</p>{PRIVACY_COMPLAINTS["en"]}</section>
<section id="automated-decisions"><h2>Automated decisions</h2><p>The store takes no decision about you based solely on automated processing, including profiling, which produces legal effects concerning you or similarly significantly affects you (Article 22 GDPR).</p></section>
<section id="changes"><h2>Changes to this policy</h2><p>If this policy changes, its new version is published on this page, with the date it was last updated.</p></section>
"""
    + PRIVACY_SERVER_LOGS_SECTION["en"],
}

_BROWSER_HELP: dict[str, str] = {
    "el": """<ul><li><a href="https://support.mozilla.org/en-US/kb/cookies-information-websites-store-on-your-computer?redirectlocale=en-US&amp;redirectslug=Cookies" target="_blank" rel="noopener noreferrer">Ρυθμίσεις cookies για το Firefox</a></li><li><a href="https://support.google.com/chrome/answer/95647?hl=en" target="_blank" rel="noopener noreferrer">Ρυθμίσεις cookies για το Chrome</a></li><li><a href="https://support.apple.com/safari" target="_blank" rel="noopener noreferrer">Ρυθμίσεις cookies για το Safari</a></li><li><a href="https://support.microsoft.com/el-gr/microsoft-edge/%CE%B1%CF%83%CF%86%CE%AC%CE%BB%CE%B5%CE%B9%CE%B1-%CE%BA%CE%B1%CE%B9-%CF%80%CF%81%CE%BF%CF%83%CF%84%CE%B1%CF%83%CE%AF%CE%B1-9459eef6-f8d8-4c6b-b3d5-d038e624da57" target="_blank" rel="noopener noreferrer">Ρυθμίσεις cookies για το Edge</a></li></ul>""",
    "en": """<ul><li><a href="https://support.mozilla.org/en-US/kb/cookies-information-websites-store-on-your-computer?redirectlocale=en-US&amp;redirectslug=Cookies" target="_blank" rel="noopener noreferrer">Cookie settings in Firefox</a></li><li><a href="https://support.google.com/chrome/answer/95647?hl=en" target="_blank" rel="noopener noreferrer">Cookie settings in Chrome</a></li><li><a href="https://support.apple.com/safari" target="_blank" rel="noopener noreferrer">Cookie settings in Safari</a></li><li><a href="https://support.microsoft.com/en-us/microsoft-edge/privacy-and-security-9459eef6-f8d8-4c6b-b3d5-d038e624da57" target="_blank" rel="noopener noreferrer">Cookie settings in Edge</a></li></ul>""",
}

COOKIES: dict[str, str] = {
    "el": f"""
<section id="intro"><h2>Εισαγωγή</h2><p>Η παρούσα πολιτική εξηγεί ποια cookies και παρόμοιες τεχνολογίες χρησιμοποιεί ο ιστότοπος {{site_host}} του καταστήματος {{store_name}}, για ποιον σκοπό, ποιοι τρίτοι λαμβάνουν δεδομένα μέσω αυτών και πώς επιλέγετε ποια επιτρέπετε.</p></section>
<section id="what-are-cookies"><h2>Τι είναι τα cookies</h2><p>Τα cookies είναι μικρά αρχεία που ένας ιστότοπος αποθηκεύει στο πρόγραμμα περιήγησής σας και διαβάζει ξανά στις επόμενες σελίδες ή επισκέψεις. Παρόμοιες τεχνολογίες είναι η τοπική αποθήκευση του προγράμματος περιήγησης και τα «pixel», μικρά τμήματα κώδικα τρίτων που στέλνουν στον πάροχό τους στοιχεία για την επίσκεψή σας. Στην παρούσα πολιτική ο όρος «cookies» καλύπτει και αυτές.</p></section>
<section id="consent"><h2>Η συγκατάθεσή σας</h2><p>Τα απολύτως αναγκαία cookies χρησιμοποιούνται χωρίς συγκατάθεση, όπως επιτρέπει το άρθρο 4 παρ. 5 του ν. 3471/2006, γιατί χωρίς αυτά ο ιστότοπος δεν μπορεί να σας παράσχει όσα ζητάτε. Όλα τα άλλα χρησιμοποιούνται μόνο αν συναινέσετε, ανά κατηγορία, στο παράθυρο που εμφανίζεται στην πρώτη σας επίσκεψη· μέχρι να επιλέξετε, δεν χρησιμοποιούνται. Η συνέχιση της περιήγησης δεν συνιστά συγκατάθεση. Μπορείτε να αλλάξετε ή να ανακαλέσετε την επιλογή σας οποτεδήποτε, το ίδιο εύκολα όπως τη δώσατε, από τις ρυθμίσεις cookies στο κάτω μέρος κάθε σελίδας· η ανάκληση δεν θίγει τη νομιμότητα της χρήσης πριν από αυτήν.</p></section>
<section id="necessary"><h2>Αναγκαία cookies του καταστήματος</h2><p>Τα θέτει το ίδιο το κατάστημα για να λειτουργεί ο ιστότοπος: για τη σύνδεση στον λογαριασμό σας και την ασφάλειά της, για το καλάθι, για τη γλώσσα και την εμφάνιση που επιλέξατε και για να θυμάται ο ιστότοπος την επιλογή σας για τα cookies. Δεν χρησιμοποιούνται για στατιστικά ή διαφήμιση και δεν διαβιβάζονται σε τρίτους.</p></section>
<section id="third-party-services"><h2>Υπηρεσίες τρίτων</h2><p>Μόνο με τη συγκατάθεσή σας, το κατάστημα χρησιμοποιεί τις παρακάτω υπηρεσίες τρίτων για στατιστικά επισκεψιμότητας και για τη μέτρηση και την εξατομίκευση διαφημίσεων. Ο πίνακας ενημερώνεται αυτόματα όταν το κατάστημα ενεργοποιεί ή απενεργοποιεί μια υπηρεσία:</p>{_block("cookie-services", "el")}<p>Τη συγκατάθεση για τις υπηρεσίες αυτές τη ζητά και τη συλλέγει το κατάστημα. Για τη συλλογή των δεδομένων μέσω του ιστοτόπου και τη διαβίβασή τους σε κάθε πάροχο, το κατάστημα και ο πάροχος είναι από κοινού υπεύθυνοι επεξεργασίας· για ό,τι κάνει στη συνέχεια ο πάροχος με τα δεδομένα, υπεύθυνος είναι ο ίδιος, σύμφωνα με την πολιτική απορρήτου του, στην οποία οδηγεί ο σύνδεσμος του πίνακα. Για τις διαβιβάσεις εκτός της ΕΕ και τις εγγυήσεις τους, δείτε την Πολιτική Απορρήτου.</p></section>
<section id="how-to-control"><h2>Ρυθμίσεις του προγράμματος περιήγησης</h2><p>Μπορείτε επίσης να διαγράψετε ή να μπλοκάρετε τα cookies από τις ρυθμίσεις του προγράμματος περιήγησής σας. Αν μπλοκάρετε τα αναγκαία cookies, ορισμένες λειτουργίες του ιστοτόπου, όπως το καλάθι, δεν θα λειτουργούν. Οδηγίες για τα πιο γνωστά προγράμματα περιήγησης:</p>{_BROWSER_HELP["el"]}</section>
""",
    "en": f"""
<section id="intro"><h2>Introduction</h2><p>This policy explains which cookies and similar technologies {{site_host}}, the site of {{store_name}}, uses, for what purpose, which third parties receive data through them and how you choose which ones you allow.</p></section>
<section id="what-are-cookies"><h2>What cookies are</h2><p>Cookies are small files a website stores in your browser and reads again on later pages or visits. Similar technologies are the browser's local storage and "pixels", small pieces of a third party's code that send its provider details of your visit. In this policy "cookies" covers them too.</p></section>
<section id="consent"><h2>Your consent</h2><p>Strictly necessary cookies are used without consent, as Article 4(5) of Greek Law 3471/2006 allows, because without them the site cannot provide what you ask for. All others are used only if you consent, category by category, in the window shown on your first visit; until you choose, they are not used. Continuing to browse is not consent. You can change or withdraw your choice at any time, as easily as you gave it, from the cookie settings at the foot of every page; withdrawing does not affect the lawfulness of the use before it.</p></section>
<section id="necessary"><h2>The store's necessary cookies</h2><p>The store sets them itself so that the site works: for signing in to your account and keeping it secure, for the basket, for the language and appearance you chose and for remembering your cookie choice. They are not used for statistics or advertising and are not disclosed to third parties.</p></section>
<section id="third-party-services"><h2>Third-party services</h2><p>Only with your consent, the store uses the third-party services below for visit statistics and to measure and personalise ads. The table is updated automatically when the store switches a service on or off:</p>{_block("cookie-services", "en")}<p>The store asks for and collects the consent to these services. For the collection of the data through the site and their disclosure to each provider, the store and the provider are joint controllers; for what the provider does with the data afterwards, the provider alone is responsible, under its own privacy policy, which the link in the table opens. For transfers outside the EU and their safeguards, see the Privacy Policy.</p></section>
<section id="how-to-control"><h2>Browser settings</h2><p>You can also delete or block cookies in your browser's settings. If you block the necessary cookies, some functions of the site, such as the basket, will not work. Instructions for the best-known browsers:</p>{_BROWSER_HELP["en"]}</section>
""",
}
