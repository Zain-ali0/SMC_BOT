import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from setting import log_message


# Email settings
SMTP_SERVER = "smtp.gmail.com"  # SMTP server for Gmail
SMTP_PORT = 587  # Default port for TLS
SENDER_EMAIL = "hunterliquidity792@gmail.com"  # Sender email address
SENDER_PASSWORD = "erlh szoo fplr nion"
RECIPIENT_EMAILS = ["zain2alabdeen2@gmail.com", "Aymanalshaheen50@gmail.com"]  # Recipient email addresses



def send_email(subject, body_html):
    """
    Sends an email with the given subject and HTML content.
    """
    try:
        # Create the email message
        msg = MIMEMultipart("alternative")
        msg['From'] = SENDER_EMAIL
        msg['To'] = ", ".join(RECIPIENT_EMAILS)
        msg['Subject'] = subject

        # Attach the HTML content
        body = MIMEText(body_html, 'html')
        msg.attach(body)

        # Connect to the SMTP server
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()  # Start secure connection
            server.login(SENDER_EMAIL, SENDER_PASSWORD)  # Login
            server.send_message(msg)  # Send the email

        log_message("Email sent successfully.", "INFO", symbol=None)
    except Exception as e:
        log_message(f"Failed to send email. Error: {e}", "ERROR", symbol=None)

def create_email_content(subject=None, message=None):
    """
    Creates an HTML email content.
    """
    subject_text = f"<h2>{subject}</h2>" if subject else ""
    message_text = f"<p>{message}</p>" if message else ""
    
    body_html = f"""
    <html>
    <head>
        <style>
            body {{
                font-family: Arial, sans-serif;
                background-color: #f4f4f4;
                margin: 0;
                padding: 0;
            }}
            .email-container {{
                max-width: 600px;
                margin: 20px auto;
                padding: 20px;
                background-color: #ffffff;
                border-radius: 8px;
                box-shadow: 0px 0px 10px rgba(0, 0, 0, 0.1);
            }}
            h1 {{
                color: #333333;
                text-align: center;
            }}
            p {{
                color: #555555;
                line-height: 1.6;
            }}
            .button {{
                display: block;
                width: 200px;
                margin: 20px auto;
                padding: 10px;
                text-align: center;
                background-color: #007bff;
                color: #ffffff;
                text-decoration: none;
                border-radius: 5px;
            }}
        </style>
    </head>
    <body>
        <div class="email-container">
            <h1>Trading Bot Alert</h1>
            <p>Hello,</p>
            {subject_text}
            {message_text}
            <p>Thank you,<br>The Liquidity Hunter Bot Rev 01_01</p>
        </div>
    </body>
    </html>
    """
    return body_html

def notify(subject, message=None):
    """
    Simplified function to send email notifications.
    """
    if not SENDER_PASSWORD:
        log_message("Email password not set. Please configure the EMAIL_PASSWORD environment variable.", "ERROR", symbol=None)
        return

    body_html = create_email_content(subject, message)
    send_email(subject, body_html)
