# Google Ads Transparency Scraper - pure HTTP, no browser needed.
FROM apify/actor-python:3.11

# First, copy just the requirements file to leverage Docker cache
COPY requirements.txt ./

# Install all packages specified in requirements.txt
RUN pip install --no-cache-dir --user -r requirements.txt

# First, copy just the requirements file to leverage Docker cache
COPY . ./

# Make sure to use the Python from the venv
RUN python3 -m pip install --no-cache-dir --user -r requirements.txt

# Specify how to run the actor
CMD ["python3", "-m", "src"]
