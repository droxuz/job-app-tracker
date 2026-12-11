import pytest

from jobtracker.gmail.classify import classify

CASES = [
    ("Thank you for applying to Shopify", "Hi Andrew, we received your application for the Software Engineer Intern position.",
     "Shopify Recruiting <no-reply@greenhouse.io>", "applied", "Shopify"),
    ("Andrew, your application was sent to Wealthsimple", "Your application was sent to Wealthsimple. Backend Developer",
     "LinkedIn <jobs-noreply@linkedin.com>", "applied", "Wealthsimple"),
    ("Update on your application", "Thank you for your interest in RBC. Unfortunately, we have decided to move forward with other candidates.",
     "RBC Careers <careers@rbc.com>", "rejected", "RBC"),
    ("Interview invitation - Data Analyst at Scotiabank", "We'd like to invite you to an interview for the Data Analyst role. Please share your availability.",
     "Talent Team <talent@scotiabank.com>", "interview", "Scotiabank"),
    ("Your CodeSignal assessment for Coinbase", "As the next step in your application, please complete the online assessment.",
     "Coinbase <no-reply@codesignal.com>", "assessment", "Coinbase"),
    ("Offer of employment", "Congratulations! We are pleased to offer you the position of Software Developer at Kinaxis.",
     "Kinaxis HR <hr@kinaxis.com>", "offer", "Kinaxis"),
    ("Your application to Platform Engineer at Cohere", "Thanks for applying. After careful consideration we will not be moving forward and are unable to offer you an interview.",
     "Cohere <no-reply@ashbyhq.com>", "rejected", "Cohere"),
    # Confirmations that describe what might happen next are still just confirmations.
    ("Your application for Software Engineer co-op is on its way",
     "Hello Andrew , Thank you for applying to the Software Engineer co-op and for your interest in Generac. "
     "We're excited to get to know you. Our Talent Acquisition Team reviews all applications and considers each "
     "candidate carefully. If we think you might be a good fit for the position, we'll contact you for additional "
     "information or to set up an interview. If you're not selected, we appreciate your interest, and we'll send "
     "you an email to let you know.", "generac@myworkday.com", "applied", "Generac"),
    ("Thank you for applying to Acme", "We received your application. Successful candidates will be invited to "
     "complete an online assessment and schedule a phone screen.", "Acme Careers <jobs@acme.com>", "applied", "Acme"),
    ("Thank you for applying to Acme", "We received your application. Should we decide to move forward with other "
     "candidates, we will let you know.", "Acme Careers <jobs@acme.com>", "applied", "Acme"),
    # A condition after the phrase doesn't hedge it.
    ("Next steps with Acme", "We'd like to invite you to an interview. Please book a time if you're still interested.",
     "Acme Careers <jobs@acme.com>", "interview", "Acme"),
    ("Update from Acme", "Unfortunately, we have decided to move forward with other candidates. We'll keep your "
     "resume on file if another role opens.", "Acme Careers <jobs@acme.com>", "rejected", "Acme"),
]


@pytest.mark.parametrize("subject,body,sender,status,company", CASES)
def test_classify(subject, body, sender, status, company):
    c = classify(subject, body, sender)
    assert c is not None
    assert c.status == status
    assert c.company == company


@pytest.mark.parametrize("subject,body", [
    ("New jobs for you: Software Engineer in Toronto", "Apply now to 12 jobs similar to Software Engineer"),
    ("Your weekly newsletter", "Read our latest blog posts"),
    ("Shopify is hiring", "Check out these job alert results"),
])
def test_noise_ignored(subject, body):
    assert classify(subject, body, "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>") is None


# Patterns seen in real ATS mail (Workday, iCIMS, Dayforce, Ashby, Greenhouse ...).
REAL = [
    ("Application Status for JR00127091 - Student, API Developer (Winter 2027)",
     "Thank you for your application and interest in employment opportunities at Sun Life. After careful consideration, we will not be moving forward with your application.",
     "slfworkdaynotifications <sunlife@myworkday.com>", "rejected", "Sun Life", "Student, API Developer (Winter 2027)"),
    ("Software Developer Intern (AI Services) 4 months – Fall 2026 Application Update",
     "Thank you for applying to our Software Developer Intern (AI Services) 4 months – Fall 2026 role at Dayforce. Unfortunately, after review, we have decided to move forward with other qualified candidates.",
     "notify@dayforce.com", "rejected", "Dayforce", "Software Developer Intern (AI Services) 4 months – Fall 2026"),
    ("Thank you for applying to Software Development Intern",
     "We would like to thank you for your interest in becoming an Interac Intern. However, we have moved forward in the process of the",
     "interac@myworkday.com", "rejected", "Interac", "Software Development Intern"),
    ("Update on your application", "We really appreciate your interest in the Co-op Student - Term 1 position, job number 55058 at TELUS. After careful consideration, we’ve decided not to move forward with your application.",
     "People & Culture at TELUS <noreply@telus.com>", "rejected", "TELUS", "Co-op Student - Term 1"),
    ("We received your Stripe Application", "Thank you for applying for the Software Engineer, Intern (Summer or Winter) role at Stripe.",
     "no-reply@us.greenhouse-mail.io", "applied", "Stripe", "Software Engineer, Intern (Summer or Winter)"),
    ("Next steps for your  TMX Job Application | Votre candidature auprès de TMX : Invitation à passer l’évaluation",
     "Thank you for applying to the AI Intern at TMX!", "TMX Recruitment <no-reply-recruitment@knockri.com>", "assessment", "TMX", "AI Intern"),
    ("Your journey with Kinaxis starts here!", "Thank you for your interest in Kinaxis! We appreciate the time you took to apply for the Intern Developer, AI Solutions position and can't wait to review your application.",
     "Kinaxis Inc. @ icims <kinaxis+autoreply@talent.icims.com>", "applied", "Kinaxis", "Intern Developer, AI Solutions"),
    ("Thanks for Applying", "We've received your application for the AI Developer – 4-Month Internship/Co-op (Winter 2027) role",
     "Contact People | Pour vous Notification <ContactPeople@intact.net>", "applied", "Intact", "AI Developer – 4-Month Internship/Co-op (Winter 2027)"),
    ("Your Application for DevOps Intern (September 2026 12 Months) at SOTI", "Thank you for your application to the DevOps Intern position at SOTI.",
     "SOTI Workday Notifications <soti@myworkday.com>", "applied", "SOTI", "DevOps Intern (September 2026 12 Months)"),
    # Employers mailing from their own domain, not an ATS.
    ("T&T - Cyber  - Co-op/Intern 2027 - Multiple Locations (136083) at Deloitte",
     "Hello Andrew\n\nThank you for your application to the position of T&T - Cyber - Co-op/Intern 2027 - Multiple "
     "Locations (reference code 136083)\n\nWe are so excited that you are interested in joining our team!",
     "Deloitte Canada Careers <noreply@deloitte.ca>", "applied", "Deloitte",
     "T&T - Cyber - Co-op/Intern 2027 - Multiple Locations"),
    ("Update on your application", "Hello Andrew\n\nThank you for your application to the position of Data Analyst "
     "(reference code 1201)\n\nUnfortunately, we will not be moving forward.",
     "Deloitte Canada Careers <noreply@deloitte.ca>", "rejected", "Deloitte Canada", "Data Analyst"),
    ("Update on your application", "Hello Andrew\n\nThank you for your application to the position of Software "
     "Engineer (AI/ML) (reference code 1202)\n\nWe will be in touch.",
     "Deloitte Canada Careers <noreply@deloitte.ca>", "applied", "Deloitte Canada", "Software Engineer (AI/ML)"),
]


@pytest.mark.parametrize("subject,body,sender,status,company,title", REAL)
def test_real_ats_mail(subject, body, sender, status, company, title):
    c = classify(subject, body, sender)
    assert (c.status, c.company, c.title) == (status, company, title)


def test_linkedin_recommendations_ignored():
    assert classify("Software Engineer, New Grad at Stripe", "View jobs picked for you", "LinkedIn <jobs-noreply@linkedin.com>") is None


def test_process_description_is_not_an_interview():
    c = classify("We’ve received your application!", "We have received your application for Student, API Developer. "
                 "Our process is simple: APPLY, ASSESSMENT, INTERVIEW, OFFER.", "sunlife@myworkday.com")
    assert c.status == "applied"


def test_title_drops_status_phrase_from_subject():
    c = classify("Your application for Software Engineer co-op is on its way",
                 "Thank you for applying to the Software Engineer co-op.", "generac@myworkday.com")
    assert c.title == "Software Engineer co-op"


def test_account_created_mail_ignored():
    assert classify("Deloitte Canada career site account created",
                    "Hello Andrew , Your candidate account has been created. You can login to the Deloitte Canada "
                    "career site after you have activated your account.", "noreply@deloitte.ca") is None
