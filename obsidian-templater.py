"""
Obsidian Templater: A tool to generate Obsidian literature notes from DOIs.
Automatically fetches metadata, downloads PDFs, and creates formatted notes.
"""

import os
import json
import shutil
import subprocess
import glob
import argparse
import html
import re
import unicodedata
from datetime import datetime
from urllib.parse import urlparse, urljoin
from habanero import Crossref
import pandas as pd
from difflib import SequenceMatcher
import csv
import requests
from bs4 import BeautifulSoup
TEMPLATE_DIR = "templates"

# File types accepted by --local-pdf
LOCAL_FILE_EXTENSIONS = (".pdf", ".epub")

# Cache for SJR data to avoid reloading on every journal article
_sjr_data_cache = None

# Cache for AIS journal URLs
_ais_journals_cache = None

def load_ais_journal_urls():
    """
    Load AIS journal URLs from ais_journals.txt file.
    
    Returns:
        set: Set of journal path prefixes (e.g., 'misqe', 'jais', 'cais')
    """
    global _ais_journals_cache
    if _ais_journals_cache is not None:
        return _ais_journals_cache
    
    journals_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ais_journals.txt')
    journal_prefixes = set()
    
    if os.path.exists(journals_file):
        with open(journals_file, 'r') as f:
            for line in f:
                line = line.strip()
                if line and 'aisel.aisnet.org' in line:
                    # Extract the journal path (e.g., 'misqe' from 'https://aisel.aisnet.org/misqe/')
                    parts = line.rstrip('/').split('/')
                    if parts:
                        journal_prefix = parts[-1]
                        if journal_prefix:
                            journal_prefixes.add(journal_prefix.lower())
    
    _ais_journals_cache = journal_prefixes
    return journal_prefixes

def is_ais_journal_url(url):
    """
    Check if an AIS eLibrary URL is from a journal (vs conference proceedings).
    
    Args:
        url (str): The AIS eLibrary URL
        
    Returns:
        bool: True if the URL is from a journal, False otherwise
    """
    journal_prefixes = load_ais_journal_urls()
    
    if not journal_prefixes:
        return False
    
    # Parse the URL and check if any segment matches a journal prefix
    # URLs like: https://aisel.aisnet.org/misqe/vol15/iss4/5/
    parsed = urlparse(url)
    path_parts = [p.lower() for p in parsed.path.strip('/').split('/') if p]
    
    for part in path_parts:
        if part in journal_prefixes:
            return True
    
    return False

# Maps BibTeX fields to their corresponding metadata fields
type_fields = {
    "conference": {
        "booktitle": "container-title",
        "month": "issued.date-parts",
        "volume": "volume",
        "number": "issue",
        "pages": "page",
        "series": "collection-title",
        "editor": "editor",
        "publisher": "publisher",
        "address": "publisher-location",
        "organization": "event.name"
    },
    "journal": {
        "journal": "container-title",
        "volume": "volume",
        "number": "issue",
        "pages": "page",
        "issn": "ISSN"
    },
    "book": {
        "booktitle": "title",
        "publisher": "publisher",
        "address": "publisher-location",
        "isbn": "ISBN",
        "edition": "edition",
        "editor": "editor",
        "pages": "page",
        "series": "container-title"
    },
    "chapter": {
        "booktitle": "collection-title",
        "publisher": "publisher",
        "address": "publisher-location",
        "pages": "page",
        "editor": "editor",
        "isbn": "ISBN",
        "series": "container-title",
        "edition": "edition",
        "chapter": "chapter"
    }
}

def normalize_crossref_works_metadata(work_message):
    """
    Convert CrossRef works API metadata to the citeproc-like shape used elsewhere.
    """
    metadata = dict(work_message)
    if "issued" not in metadata:
        for key in ("published-print", "published-online", "published", "created"):
            date_obj = metadata.get(key)
            if isinstance(date_obj, dict) and date_obj.get("date-parts"):
                metadata["issued"] = date_obj
                break
    return metadata

def classify_publication_type(metadata):
    """
    Determine publication type from metadata and normalize the display type.
    """
    container_title = metadata.get("container-title", "")
    if isinstance(container_title, list):
        container_title = container_title[0] if container_title else ""
    container_title_lower = container_title.lower() if container_title else ""

    pub_type = "Misc"
    metadata_type = metadata.get("type", "")

    if metadata_type == "proceedings-article" or \
       "conference" in container_title_lower or \
       "proceedings" in container_title_lower:
        pub_type = "conference"
        metadata["type"] = "Conference Proceedings"
    elif metadata_type == "book-chapter":
        pub_type = "chapter"
        metadata["type"] = "Book Chapter"
    elif metadata_type in ("book", "edited-book", "monograph"):
        pub_type = "book"
        metadata["type"] = "Book"
    elif metadata_type == "journal-article":
        pub_type = "journal"
        metadata["type"] = "Journal Article"

    return metadata, pub_type

def normalize_doi(doi):
    """
    Strip resolver URL or "doi:" prefixes so only the bare DOI remains.
    """
    doi = doi.strip()
    doi = re.sub(r'^(https?://)?(dx\.)?doi\.org/', '', doi, flags=re.IGNORECASE)
    doi = re.sub(r'^doi:\s*', '', doi, flags=re.IGNORECASE)
    return doi

def get_metadata_from_doi(doi):
    """
    Fetch metadata for a given DOI using CrossRef API.
    
    Args:
        doi (str): The DOI to fetch metadata for
        
    Returns:
        tuple: (metadata dict, publication type) or (None, None) if failed
    """
    metadata = None

    try:
        # Query doi.org directly so non-CrossRef DOIs (e.g. DataCite/arXiv) also resolve;
        # habanero's citeproc-json always goes to api.crossref.org
        response = requests.get(
            f"https://doi.org/{doi}",
            headers={"Accept": "application/vnd.citationstyles.csl+json"},
            timeout=30,
        )
        response.raise_for_status()
        metadata = response.json()
        print("Successfully retrieved metadata")
    except Exception as e:
        print(f"Content negotiation timed out or failed ({e}); trying CrossRef works API...")

    if metadata is None:
        try:
            response = Crossref().works(ids=doi)
            metadata = normalize_crossref_works_metadata(response["message"])
            print("Successfully retrieved metadata from CrossRef works API")
        except Exception as e:
            print(f"Failed to retrieve metadata for this DOI: {e}")
            return None, None

    metadata, pub_type = classify_publication_type(metadata)
    return metadata, pub_type

def download_pdf_with_pypaperbot(doi, save_dir):
    """
    Download PDF for a given DOI using PyPaperBot.
    
    Args:
        doi (str): The DOI to download PDF for
        save_dir (str): Directory to save the PDF
        
    Returns:
        str: Path to downloaded PDF or None if failed
    """
    try:
        os.makedirs(save_dir, exist_ok=True)
        
        # Clean up any existing PDFs in the save directory
        for pdf in glob.glob(os.path.join(save_dir, "*.pdf")):
            try:
                os.remove(pdf)
            except OSError:
                pass  # Ignore errors if file can't be removed
        
        # Create a unique temporary directory for this download
        temp_dir = os.path.join(save_dir, f"temp_{doi.replace('/', '_')}")
        os.makedirs(temp_dir, exist_ok=True)
        
        cmd = ["python3", "-m", "PyPaperBot", "--doi", doi, "--dwn-dir", temp_dir]
        # Run subprocess with output redirected to devnull and timeout
        print(f"Running PyPaperBot (this may take a while)...")
        with open(os.devnull, 'w') as devnull:
            subprocess.run(cmd, stdout=devnull, stderr=devnull, check=True, timeout=300)  # 5 minute timeout

        # Find the downloaded PDF in the temporary directory
        pdfs = sorted(glob.glob(os.path.join(temp_dir, "*.pdf")), key=os.path.getmtime, reverse=True)
        if pdfs:
            # Move the PDF to the main save directory
            final_pdf = os.path.join(save_dir, os.path.basename(pdfs[0]))
            shutil.move(pdfs[0], final_pdf)
            # Clean up the temporary directory
            shutil.rmtree(temp_dir)
            print("PDF was found and downloaded successfully")
            return final_pdf
        else:
            # Clean up the temporary directory if no PDF was found
            shutil.rmtree(temp_dir)
            print("No PDF was found for this DOI")
            return None
    except subprocess.TimeoutExpired:
        # Clean up the temporary directory on timeout
        if 'temp_dir' in locals() and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        print("PDF download timed out after 5 minutes")
        return None
    except subprocess.CalledProcessError:
        # Clean up the temporary directory on error
        if 'temp_dir' in locals() and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        print("No PDF was found for this DOI")
        return None
    except Exception as e:
        # Clean up the temporary directory on any other error
        if 'temp_dir' in locals() and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        print(f"Error downloading PDF: {str(e)}")
        return None

def create_bibtex_string(metadata, alias):
    """
    Create a BibTeX string from metadata.
    
    Args:
        metadata (dict): Publication metadata
        alias (str): Citation key
        
    Returns:
        str: Formatted BibTeX entry
    """
    # Format author list with cleaned names
    authors = metadata.get("author", [])
    valid_authors = []
    for author in authors:
        cleaned_name = clean_author_name(author)
        if cleaned_name:
            valid_authors.append(author)
    
    # For books, use editors as authors if no authors are present
    if metadata.get("type") == "Book" and not valid_authors:
        editors = metadata.get("editor", [])
        valid_editors = []
        for editor in editors:
            cleaned_name = clean_author_name(editor)
            if cleaned_name:
                valid_editors.append(editor)
        if valid_editors:
            valid_authors = valid_editors
            # Clear the editors list since we're using them as authors
            editors = []
    
    author_entries = " and ".join(
        f"{a.get('family', '').strip()}, {a.get('given', '').strip()}" for a in valid_authors
    )
    
    # Format editor list with cleaned names (only if we haven't used them as authors)
    editors = metadata.get("editor", [])
    valid_editors = []
    for editor in editors:
        cleaned_name = clean_author_name(editor)
        if cleaned_name:
            valid_editors.append(editor)
    
    editor_entries = " and ".join(
        f"{e.get('family', '').strip()}, {e.get('given', '').strip()}" for e in valid_editors
    )
    
    # Extract year and month
    year = metadata.get("issued", {}).get("date-parts", [[None]])[0][0]
    month = metadata.get("issued", {}).get("date-parts", [[None]])[0][1] if len(metadata.get("issued", {}).get("date-parts", [[None]])[0]) > 1 else None

    # Helper function to safely get and format metadata values for BibTeX
    def get_metadata_value(key, default=""):
        value = metadata.get(key, default)
        if isinstance(value, list):
            value = value[0] if value else default
        # First deescape any HTML entities
        value = html.unescape(str(value))
        # Then escape for BibTeX
        return value.replace("&", "\\&")

    # Common fields for all types
    common_fields = {
        "author": author_entries,
        "title": get_metadata_value("title"),
        "year": year or "",
        "doi": metadata.get("DOI", ""),
        "type": metadata.get("type", "")
    }

    # Determine entry type and fields based on publication type
    pub_type = metadata.get("type", "").lower().replace(" ", "")
    if "conference" in pub_type:
        entry_type = "inproceedings"
        fields = {**common_fields, **{k: get_metadata_value(v) for k, v in type_fields["conference"].items()}}
        if editor_entries:
            fields["editor"] = editor_entries
        # Add howpublished (AIS URL) if no DOI is present
        if not fields.get("doi") or not fields["doi"].strip():
            url = metadata.get("URL", "")
            if url:
                fields["howpublished"] = get_metadata_value("URL")
        # Add paper_type as note if available
        paper_type = metadata.get("paper_type", "")
        if paper_type:
            # Check if there's already a note field and append to it, or create new one
            existing_note = fields.get("note", "")
            if existing_note:
                fields["note"] = f"{existing_note}, Paper Type: {paper_type}"
            else:
                fields["note"] = f"Paper Type: {paper_type}"
    elif "journal" in pub_type:
        entry_type = "article"
        fields = {**common_fields, **{k: get_metadata_value(v) for k, v in type_fields["journal"].items()}}
        # Take first ISSN if multiple exist
        if isinstance(metadata.get("ISSN"), list):
            fields["issn"] = metadata.get("ISSN", [""])[0]
    elif "book" in pub_type and "chapter" not in pub_type:
        entry_type = "book"
        fields = {**common_fields, **{k: get_metadata_value(v) for k, v in type_fields["book"].items()}}
        # Take first ISBN if multiple exist
        if isinstance(metadata.get("ISBN"), list):
            fields["isbn"] = metadata.get("ISBN", [""])[0]
        if editor_entries:
            fields["editor"] = editor_entries
    elif "chapter" in pub_type:
        entry_type = "inbook"
        fields = {**common_fields, **{k: get_metadata_value(v) for k, v in type_fields["chapter"].items()}}
        # Take first ISBN if multiple exist
        if isinstance(metadata.get("ISBN"), list):
            fields["isbn"] = metadata.get("ISBN", [""])[0]
        if editor_entries:
            fields["editor"] = editor_entries
    else:
        entry_type = "misc"
        fields = common_fields

    # Handle page ranges in BibTeX
    if "pages" in fields:
        # If there's already a double hyphen, keep it
        if "--" not in fields["pages"]:
            fields["pages"] = fields["pages"].replace("-", "--")
    
    # Remove empty DOI field from BibTeX
    if "doi" in fields and (not fields["doi"] or not fields["doi"].strip()):
        del fields["doi"]

    # Format BibTeX string
    bibtex = f"@{entry_type}{{{alias},\n"
    for key, val in fields.items():
        bibtex += f"\t{key}={{{val}}},\n"
    bibtex = bibtex.rstrip(",\n") + "\n}"
    return bibtex

def load_sjr_data():
    """
    Load SCImago Journal Rankings data from CSV.
    Uses a module-level cache to avoid reloading on every call.
    
    Returns:
        pd.DataFrame: DataFrame containing SJR data
    """
    global _sjr_data_cache
    if _sjr_data_cache is not None:
        return _sjr_data_cache
    
    try:
        # Try with different CSV parsing options
        _sjr_data_cache = pd.read_csv('scimagojr_2024.csv', sep=';', quoting=csv.QUOTE_ALL)
        return _sjr_data_cache
    except Exception as e:
        print(f"Warning: Could not load SJR data: {str(e)}")
        return None

def normalize_journal_name(name):
    """
    Normalize journal name for comparison.
    
    Args:
        name (str): Journal name to normalize
        
    Returns:
        str: Normalized journal name
    """
    if not name:
        return ""
    # Convert to lowercase
    name = name.lower()
    # Replace common variations
    name = name.replace(" & ", " and ")
    name = name.replace("&", " and ")
    # Remove common words
    name = name.replace("the ", "")
    # Remove punctuation
    name = ''.join(c for c in name if c.isalnum() or c.isspace())
    return name.strip()

def find_journal_metrics(journal_name, sjr_data):
    """
    Find journal metrics using fuzzy matching.
    
    Args:
        journal_name (str): Name of the journal to find
        sjr_data (pd.DataFrame): SJR data
        
    Returns:
        dict: Journal metrics or None if not found
    """
    if sjr_data is None or not journal_name:
        return None
        
    normalized_search = normalize_journal_name(journal_name)
    
    # Try exact match first - use iloc for better performance than iterrows
    print("Searching for exact match...")
    exact_match = None
    # Limit search to first 5000 rows for performance (most journals should be in top results)
    max_search_rows = min(5000, len(sjr_data))
    for idx in range(max_search_rows):
        row = sjr_data.iloc[idx]
        normalized_title = normalize_journal_name(row['Title'])
        if normalized_title == normalized_search:
            exact_match = row
            break
    
    if exact_match is not None:
        # Split areas by semicolon and create a list
        areas = exact_match['Areas']
        areas_list = [area.strip() for area in areas.split(';')] if pd.notna(areas) else []
        
        return {
            'SJR Best Quartile': exact_match['SJR Best Quartile'],
            'H index': exact_match['H index'],
            'Citations / Doc. (2years)': exact_match['Citations / Doc. (2years)'],
            'Publisher': exact_match['Publisher'],
            'Areas': areas_list
        }
    
    # Try fuzzy matching if no exact match
    print("No exact match found, trying fuzzy matching...")
    best_ratio = 0
    best_match = None
    
    # Limit fuzzy matching to first 10000 rows to prevent hanging on very large datasets
    max_rows = min(10000, len(sjr_data))
    for idx in range(max_rows):
        row = sjr_data.iloc[idx]
        normalized_title = normalize_journal_name(row['Title'])
        ratio = SequenceMatcher(None, normalized_search, normalized_title).ratio()
        if ratio > 0.9 and ratio > best_ratio:
            best_ratio = ratio
            best_match = row
    
    if best_match is not None:
        # Split areas by semicolon and create a list
        areas = best_match['Areas']
        areas_list = [area.strip() for area in areas.split(';')] if pd.notna(areas) else []
        
        return {
            'SJR Best Quartile': best_match['SJR Best Quartile'],
            'H index': best_match['H index'],
            'Citations / Doc. (2years)': best_match['Citations / Doc. (2years)'],
            'Publisher': best_match['Publisher'],
            'Areas': areas_list
        }
    
    return None

def clean_author_name(author):
    """
    Clean and validate an author name.
    
    Args:
        author (dict or str): Author information
        
    Returns:
        str: Cleaned name or None if invalid
    """
    if isinstance(author, dict):
        given = author.get('given', '').strip()
        family = author.get('family', '').strip()
        if given or family:  # If either given or family name exists
            return f"{given} {family}".strip()
    elif isinstance(author, str):
        name = author.strip()
        if name:  # If string is not empty or just whitespace
            return name
    return None

# Maps German umlauts and letters without a Unicode decomposition to ASCII equivalents
# (all other accented letters are handled by stripping diacritics in to_ascii)
ASCII_TRANSLATION = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue",
    "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",
    "ß": "ss",
    "æ": "ae", "Æ": "Ae", "œ": "oe", "Œ": "Oe",
    "ø": "o", "Ø": "O", "ł": "l", "Ł": "L",
    "đ": "d", "Đ": "D", "ð": "d", "Ð": "D",
    "þ": "th", "Þ": "Th", "ı": "i",
})

def to_ascii(text):
    """
    Transliterate non-ASCII letters to their closest ASCII equivalents.
    
    Args:
        text (str): Text to transliterate
        
    Returns:
        str: Transliterated text (e.g., "Müller" -> "Mueller", "Núñez" -> "Nunez")
    """
    text = text.translate(ASCII_TRANSLATION)
    # Decompose accented letters (é -> e + ´) and drop the combining marks
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))

def clean_lastname_for_alias(lastname):
    """
    Clean lastname for use in alias and filenames.
    
    Args:
        lastname (str): Lastname to clean
        
    Returns:
        str: Cleaned lastname with underscores
    """
    if not lastname:
        return "Unknown"
    # Transliterate non-ASCII letters (umlauts, accents, ø, æ, ...) to ASCII
    cleaned = to_ascii(lastname.strip())
    # Replace internal spaces with underscores
    cleaned = cleaned.replace(' ', '_')
    # Replace any remaining unsafe characters (/, :, etc.)
    cleaned = re.sub(r'[^A-Za-z0-9_]', '_', cleaned)
    cleaned = re.sub(r'_+', '_', cleaned).strip('_')
    return cleaned or "Unknown"

def get_first_valid_author(authors):
    """
    Get the first valid author from the list.
    
    Args:
        authors (list): List of author dictionaries or strings
        
    Returns:
        str: First valid author's family name or "Unknown"
    """
    if not authors:
        return "Unknown"
    
    for author in authors:
        if isinstance(author, dict):
            family = author.get('family', '').strip()
            if family:
                return clean_lastname_for_alias(family)
        elif isinstance(author, str):
            name = author.strip()
            if name:
                # Try to extract family name (last word)
                parts = name.split()
                if parts:
                    return clean_lastname_for_alias(parts[-1])
    return "Unknown"

def fill_template(template_path, metadata, pdf_filename, pdf_output_dir, related_projects=None):
    """
    Fill template with metadata and return formatted content.
    
    Args:
        template_path (str): Path to template file
        metadata (dict): Publication metadata
        pdf_filename (str): Name of PDF file
        pdf_output_dir (str): Directory containing PDF
        related_projects (str): Related projects to add to the note (optional)
        
    Returns:
        tuple: (formatted content, citation key)
    """
    with open(template_path, "r", encoding="utf-8") as f:
        content = f.read()

    # Helper function to escape double quotes for YAML strings
    def escape_yaml_quotes(value):
        if isinstance(value, str):
            # Escape double quotes by doubling them or using backslash
            return value.replace('"', '\\"')
        return value
    
    # Helper function to safely get and format metadata values for markdown
    def get_metadata_value(key, default="", escape_quotes=True):
        value = metadata.get(key, default)
        if isinstance(value, list):
            value = value[0] if value else default
        # Deescape any HTML entities
        value = html.unescape(str(value))
        # Escape double quotes for YAML if requested
        if escape_quotes:
            value = escape_yaml_quotes(value)
        return value

    # Extract basic metadata
    year = metadata.get("issued", {}).get("date-parts", [[None]])[0][0]
    month = metadata.get("issued", {}).get("date-parts", [[None]])[0][1] if len(metadata.get("issued", {}).get("date-parts", [[None]])[0]) > 1 else None
    
    # Clean and filter authors
    authors = metadata.get("author", [])
    valid_authors = []
    for author in authors:
        cleaned_name = clean_author_name(author)
        if cleaned_name:
            valid_authors.append(author)
    
    # For books, use editors as authors if no authors are present
    if metadata.get("type") == "Book" and not valid_authors:
        editors = metadata.get("editor", [])
        valid_editors = []
        for editor in editors:
            cleaned_name = clean_author_name(editor)
            if cleaned_name:
                valid_editors.append(editor)
        if valid_editors:
            valid_authors = valid_editors
    
    # Get first valid author for alias
    first_author = get_first_valid_author(valid_authors)
    alias = f"{first_author}{year}"
    imported_date = datetime.today().strftime("%Y-%m-%d")
    status = "Imported" if pdf_filename else "NoPDF"

    # Format author and editor lists with newline only if there are items
    author_list = "".join(f"  - \"{escape_yaml_quotes(clean_author_name(a))}\"\n" for a in valid_authors)
    author_list = f"\n{author_list}" if author_list else "No authors found"
    
    # Clean and filter editors (only if we haven't used them as authors)
    editors = metadata.get("editor", [])
    valid_editors = []
    for editor in editors:
        cleaned_name = clean_author_name(editor)
        if cleaned_name:
            valid_editors.append(editor)
    
    editor_list = "".join(f"  - \"{escape_yaml_quotes(clean_author_name(e))}\"\n" for e in valid_editors)
    editor_list = f"\n{editor_list}" if editor_list else ""

    # Quote wikilinks so YAML reads them as strings ("[[A]]") instead of nested lists ([["A"]])
    related_projects = related_projects or ""
    project_links = re.findall(r'\[\[.+?\]\]', related_projects)
    if len(project_links) == 1:
        related_projects = f'"{project_links[0]}"'
    elif project_links:
        related_projects = "".join(f'\n  - "{link}"' for link in project_links)

    # Common placeholders for all types
    placeholders = {
        "alias": alias,
        "imported_date": imported_date,
        "status": status,
        "author_list": author_list.rstrip(),
        "title": get_metadata_value("title"),
        "year": year or "",
        "month": month or "",
        "doi": metadata.get("DOI", "") or "",
        "howpublished": get_metadata_value("URL", default=""),
        "pdf_link": pdf_filename if pdf_filename else "PDF not available",
        "bibtex": create_bibtex_string(metadata, alias),
        "related_projects": related_projects
    }

    # Add journal metrics if this is a journal article
    if metadata.get("type") == "Journal Article":
        # Load SJR data
        print("Loading SJR data...")
        sjr_data = load_sjr_data()
        journal_name = get_metadata_value("container-title")
        print(f"Searching for journal metrics for: {journal_name}")
        journal_metrics = find_journal_metrics(journal_name, sjr_data)
        print("Journal metrics lookup completed.")
        
        # Format institutions list for journals
        institutions_list = ""
        institutions = metadata.get("institutions", [])
        if institutions:
            institutions_list = "".join(f"  - \"{escape_yaml_quotes(inst)}\"\n" for inst in institutions)
            institutions_list = f"\n{institutions_list}" if institutions_list else ""
        
        # Get howpublished (AIS URL) - only if there's no DOI
        howpublished = ""
        doi_value = metadata.get("DOI", "") or ""
        if not doi_value:
            url = metadata.get("URL", "")
            if url:
                howpublished = url
        
        # Add journal-specific placeholders
        placeholders.update({
            "journal": journal_name,
            "volume": get_metadata_value("volume"),
            "number": get_metadata_value("issue"),
            "pages": get_metadata_value("page"),
            "issn": metadata.get("ISSN", [""])[0] if isinstance(metadata.get("ISSN"), list) else metadata.get("ISSN", ""),
            "institutions_list": institutions_list.rstrip(),
            "howpublished": howpublished
        })
        
        if journal_metrics:
            # Format areas as a markdown list with quotes around each area
            areas_list = journal_metrics['Areas']
            areas_markdown = "\n".join([f"  - \"{area}\"" for area in areas_list]) if areas_list else "No areas found"
            areas_markdown = f"\n{areas_markdown}" if areas_list else areas_markdown
            
            # Convert numeric values to string and replace comma with dot
            h_index = str(journal_metrics['H index']).replace(',', '.')
            citations_per_doc = str(journal_metrics['Citations / Doc. (2years)']).replace(',', '.')
            
            placeholders.update({
                "sjr_quartile": journal_metrics['SJR Best Quartile'],
                "h_index": h_index,
                "citations_per_doc": citations_per_doc,
                "sjr_publisher": journal_metrics['Publisher'],
                "sjr_areas": areas_markdown,
                "sjr_year": "2024"  # Add hardcoded SJR year
            })
        else:
            placeholders.update({
                "sjr_quartile": "Not found in SJR",
                "h_index": "Not found in SJR",
                "citations_per_doc": "Not found in SJR",
                "sjr_publisher": "Not found in SJR",
                "sjr_areas": "Not found in SJR",
                "sjr_year": "Not found in SJR"
            })

    # Add type-specific placeholders
    if metadata.get("type") == "Conference Proceedings":
        # Format institutions list
        institutions_list = ""
        institutions = metadata.get("institutions", [])
        if institutions:
            institutions_list = "".join(f"  - \"{escape_yaml_quotes(inst)}\"\n" for inst in institutions)
            institutions_list = f"\n{institutions_list}" if institutions_list else ""
        
        # Get abstract (can come from CrossRef or HTML extraction)
        abstract = metadata.get("abstract", "")
        # If abstract is a list, take the first element
        if isinstance(abstract, list) and abstract:
            abstract = abstract[0]
        if not abstract:
            abstract = ""
        # Escape double quotes for YAML
        abstract = escape_yaml_quotes(abstract)
        
        # Get howpublished (AIS URL) - only if there's no DOI
        howpublished = ""
        doi_value = metadata.get("DOI", "") or ""
        if not doi_value:
            # No DOI, so add the AIS URL if available
            url = metadata.get("URL", "")
            if url:
                howpublished = url
        
        # Get note (paper_type if available)
        note = ""
        paper_type = metadata.get("paper_type", "")
        if paper_type:
            note = f"Paper Type: {paper_type}"
        
        # Get track and comments info if available (escape quotes for YAML)
        track = escape_yaml_quotes(metadata.get("track", ""))
        comments = escape_yaml_quotes(metadata.get("comments", ""))
        
        placeholders.update({
            "booktitle": get_metadata_value("container-title"),
            "month": month or "",
            "volume": get_metadata_value("volume"),
            "number": get_metadata_value("issue"),
            "pages": get_metadata_value("page").replace("--", "-"),
            "series": get_metadata_value("collection-title"),
            "editor_list": editor_list.rstrip(),
            "publisher": get_metadata_value("publisher"),
            "address": get_metadata_value("publisher-location"),
            "organization": get_metadata_value("event.name"),
            "abstract": abstract,
            "institutions_list": institutions_list.rstrip(),
            "howpublished": howpublished,
            "note": note,
            "track": track,
            "comments": comments
        })
    elif metadata.get("type") == "Book":
        placeholders.update({
            "booktitle": get_metadata_value("title"),
            "publisher": get_metadata_value("publisher"),
            "address": get_metadata_value("publisher-location"),
            "isbn": metadata.get("ISBN", [""])[0] or "",  # Take first ISBN if multiple exist
            "edition": get_metadata_value("edition"),
            "editor_list": editor_list.rstrip(),
            "pages": get_metadata_value("page").replace("--", "-"),
            "series": get_metadata_value("container-title")
        })
    elif metadata.get("type") == "Book Chapter":
        placeholders.update({
            "booktitle": get_metadata_value("collection-title"),
            "publisher": get_metadata_value("publisher"),
            "address": get_metadata_value("publisher-location"),
            "pages": get_metadata_value("page").replace("--", "-"),
            "editor_list": editor_list.rstrip(),
            "isbn": metadata.get("ISBN", [""])[0] or "",  # Take first ISBN if mu exist
            "series": get_metadata_value("container-title"),
            "edition": get_metadata_value("edition"),
            "chapter": get_metadata_value("chapter")
        })

    # Replace all placeholders in template
    for key, val in placeholders.items():
        content = content.replace(f"{{{{{key}}}}}", str(val))

    if pdf_filename and pdf_filename.lower().endswith(".epub"):
        content = content.replace("|Link to PDF]]", "|Link to EPUB]]")
    
    # Handle empty DOI - remove the entire DOI line if DOI is empty
    doi_value = placeholders.get("doi", "")
    if not doi_value or doi_value.strip() == "":
        # Remove the DOI line (handles different formats)
        # Match lines like "doi: "[...](...)" or "doi: ..." with optional whitespace
        content = re.sub(r'^doi:\s*.*$', '', content, flags=re.MULTILINE)
        # Clean up any double newlines that might result
        content = re.sub(r'\n\n\n+', '\n\n', content)
    
    # Handle empty note - remove the entire note line if note is empty
    note_value = placeholders.get("note", "")
    if not note_value or note_value.strip() == "":
        # Remove the note line
        content = re.sub(r'^note:\s*.*$', '', content, flags=re.MULTILINE)
        # Clean up any double newlines that might result
        content = re.sub(r'\n\n\n+', '\n\n', content)

    return content, alias

def clean_title_for_filename(title):
    """
    Clean title for use in filename.
    
    Args:
        title (str): Title to clean
        
    Returns:
        str: Cleaned title
    """
    return ''.join(c for c in title if c.isalnum() or c.isspace()).replace(' ', '_')

def check_paper_exists(markdown_output_dir, alias, title):
    """
    Check if a paper with the given alias and similar title already exists in any subdirectory.
    Searches recursively through all year/quarter folders.
    
    Args:
        markdown_output_dir (str): Base directory for markdown files
        alias (str): Citation key (e.g., "Smith2024")
        title (str): Publication title
        
    Returns:
        str: Path to existing file if found, None otherwise
    """
    # Clean the title for filename matching
    cleaned_title = clean_title_for_filename(title)
    filename = f"{alias}_{cleaned_title}.md"
    
    # Search recursively in all subdirectories
    for root, dirs, files in os.walk(markdown_output_dir):
        for file in files:
            # Exact match on full filename (alias + title)
            if file == filename:
                return os.path.join(root, file)
            
            # Also check for similar titles with same alias (handles minor title differences)
            # Only match if the file has the same alias AND similar title
            if file.startswith(f"{alias}_") and file.endswith(".md"):
                # Extract the title part from the existing filename
                existing_title = file[len(alias)+1:-3]  # Remove "alias_" prefix and ".md" suffix
                # Use fuzzy matching to detect similar titles (threshold 0.85)
                similarity = SequenceMatcher(None, cleaned_title.lower(), existing_title.lower()).ratio()
                if similarity > 0.85:
                    return os.path.join(root, file)
    
    return None

def save_markdown(content, alias, output_dir, title):
    """
    Save markdown content to file.
    
    Args:
        content (str): Content to save
        alias (str): Citation key
        output_dir (str): Output directory
        title (str): Publication title
        
    Returns:
        str: Path to saved file, or None if file already exists
    """
    # Check if file already exists anywhere in the output directory
    existing_file = check_paper_exists(output_dir, alias, title)
    if existing_file:
        print(f"Paper already exists at: {existing_file}")
        return None
    
    # Create year and quarter directories
    current_date = datetime.today()
    year = current_date.year
    quarter = f"Q{(current_date.month-1)//3 + 1}"
    
    year_dir = os.path.join(output_dir, str(year))
    quarter_dir = os.path.join(year_dir, quarter)
    os.makedirs(quarter_dir, exist_ok=True)
    
    filename = f"{alias}_{clean_title_for_filename(title)}.md"
    filepath = os.path.join(quarter_dir, filename)
    
    # Ensure we're not double-escaping ampersands
    content = content.replace("\\&amp;", "\\&")
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    return filepath

def rename_and_copy_pdf(pdf_path, alias, pdf_output_dir, title):
    """
    Copy a PDF or EPUB to the output directory with a new name, keeping its extension.
    
    Args:
        pdf_path (str): Path to source PDF or EPUB
        alias (str): Citation key
        pdf_output_dir (str): PDF directory
        title (str): Publication title
        
    Returns:
        str: Path to copied PDF
    """
    if not pdf_path:
        return None

    # Create PDF output directory if it doesn't exist
    os.makedirs(pdf_output_dir, exist_ok=True)

    # Extract year from alias (last 4 characters)
    year = alias[-4:]
    # Clean the alias (in case it wasn't cleaned before)
    cleaned_alias = clean_lastname_for_alias(alias[:-4]) + year

    # Copy file to output directory
    extension = os.path.splitext(pdf_path)[1].lower() or ".pdf"
    new_filename = f"{cleaned_alias}_{clean_title_for_filename(title)}{extension}"
    shutil.copy(pdf_path, os.path.join(pdf_output_dir, new_filename))
    
    return new_filename

def check_required_fields(metadata, pub_type):
    """
    Check for missing required fields based on publication type.
    
    Args:
        metadata (dict): Publication metadata
        pub_type (str): Publication type
        
    Returns:
        list: List of missing fields
    """
    if pub_type in type_fields:
        missing_fields = []
        for field, metadata_field in type_fields[pub_type].items():
            if not metadata.get(metadata_field):
                missing_fields.append(field)
        
        if missing_fields:
            print(f"\033[91mWarning: Missing fields for: {', '.join(missing_fields)}\033[0m")
        return missing_fields
    return []

def normalize_ais_url(ais_input):
    """
    Normalize AIS eLibrary URL or path to a consistent format.
    
    Handles both:
    - Full URLs: "https://aisel.aisnet.org/icis2024/general_is/general_is/11/"
    - Shortened paths: "icis2024/general_is/general_is/11/"
    
    Args:
        ais_input (str): AIS eLibrary URL or path
        
    Returns:
        tuple: (normalized_path, full_url)
            - normalized_path: Path without domain (e.g., "icis2024/general_is/general_is/11/")
            - full_url: Complete URL (e.g., "https://aisel.aisnet.org/icis2024/general_is/general_is/11/")
    """
    # Remove leading/trailing whitespace
    ais_input = ais_input.strip()
    
    # Base URL for AIS eLibrary
    base_url = "https://aisel.aisnet.org"
    
    # If it's a full URL, extract the path
    if ais_input.startswith("http://") or ais_input.startswith("https://"):
        # Parse URL to extract path
        parsed = urlparse(ais_input)
        # Get path and remove leading/trailing slashes
        path = parsed.path.strip("/")
        # Reconstruct full URL
        full_url = f"{parsed.scheme}://{parsed.netloc}/{path}/"
        return path, full_url
    
    # If it's already a shortened path, construct full URL
    path = ais_input.strip("/")
    full_url = f"{base_url}/{path}/"
    return path, full_url

def fetch_ais_html(ais_url):
    """
    Fetch HTML content from AIS eLibrary URL.
    
    Args:
        ais_url (str): Full AIS eLibrary URL
        
    Returns:
        BeautifulSoup: Parsed HTML content or None if failed
    """
    try:
        response = requests.get(ais_url, timeout=10)
        response.raise_for_status()
        return BeautifulSoup(response.content, 'html.parser')
    except Exception as e:
        print(f"Error fetching HTML from {ais_url}: {str(e)}")
        return None

def extract_doi_from_html(soup):
    """
    Extract DOI from a div with ID "doi" in the HTML.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        
    Returns:
        str: DOI string if found and valid, None otherwise
    """
    if soup is None:
        return None
    
    doi_div = soup.find('div', id='doi')
    if doi_div:
        p_tag = doi_div.find('p')
        if p_tag:
            doi_text = p_tag.get_text().strip()
            # Only return if we have actual content that looks like a DOI
            # A valid DOI typically starts with "10." (DOI prefix)
            if doi_text and len(doi_text) > 0:
                # Check if it looks like a DOI (contains "10." prefix)
                if '10.' in doi_text or doi_text.startswith('10.'):
                    return doi_text
                # If the div exists but doesn't contain a valid DOI, return None
                # This handles cases where the div exists but is empty or has placeholder text
    return None

def extract_paper_number_from_html(soup):
    """
    Extract paper number from a div with ID "paper_no" in the HTML.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        
    Returns:
        str: Paper number string if found, None otherwise
    """
    if soup is None:
        return None
    
    paper_no_div = soup.find('div', id='paper_no')
    if paper_no_div:
        p_tag = paper_no_div.find('p')
        if p_tag:
            paper_no_text = p_tag.get_text().strip()
            if paper_no_text and len(paper_no_text) > 0:
                return paper_no_text
    return None

def extract_paper_type_from_html(soup):
    """
    Extract paper type from a div with ID "paper_type" in the HTML.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        
    Returns:
        str: Paper type string if found, None otherwise
    """
    if soup is None:
        return None
    
    paper_type_div = soup.find('div', id='paper_type')
    if paper_type_div:
        p_tag = paper_type_div.find('p')
        if p_tag:
            paper_type_text = p_tag.get_text().strip()
            if paper_type_text and len(paper_type_text) > 0:
                return paper_type_text
    return None

def extract_ais_pdf_url(soup, base_url):
    """
    Extract PDF download URL from AIS eLibrary page.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        base_url (str): Base URL of the AIS page
        
    Returns:
        str: PDF download URL if found, None otherwise
    """
    if soup is None:
        print("Error: Cannot extract PDF URL - HTML content is None")
        return None
    
    # Look for link with id="pdf"
    pdf_link = soup.find('a', id='pdf', href=True)
    if pdf_link:
        href = pdf_link.get('href', '')
        # Clean up HTML entities in URL (e.g., &amp; -> &)
        href = html.unescape(href)
        # Make URL absolute if it's relative
        if href.startswith('http'):
            return href
        else:
            return urljoin(base_url, href)
    else:
        print("Error: PDF download link with id='pdf' not found on AIS page")
        return None

def download_pdf_from_url(pdf_url, save_dir):
    """
    Download PDF from a direct URL.
    
    Args:
        pdf_url (str): URL to the PDF file
        save_dir (str): Directory to save the PDF
        
    Returns:
        str: Path to downloaded PDF or None if failed
    """
    try:
        os.makedirs(save_dir, exist_ok=True)
        
        # Get the PDF filename from URL or generate one
        from urllib.parse import urlparse
        parsed_url = urlparse(pdf_url)
        filename = os.path.basename(parsed_url.path)
        if not filename or not filename.endswith('.pdf'):
            filename = f"downloaded_{hash(pdf_url) % 10000}.pdf"
        
        pdf_path = os.path.join(save_dir, filename)
        
        # Prepare cookies for AIS eLibrary authentication
        cookies = {}
        if 'aisel.aisnet.org' in pdf_url:
            # AIS eLibrary requires authentication cookie for PDF downloads
            # Read cookie from .secrets.txt JSON file in the script's directory
            secrets_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.secrets.txt')
            ais_cookie = ''
            if os.path.exists(secrets_file):
                with open(secrets_file, 'r') as f:
                    secrets = json.load(f)
                    ais_cookie = secrets.get('ais_auth_cookie', '')
            cookies['BPAuth201311'] = ais_cookie
        
        # Download the PDF
        print(f"Downloading PDF from: {pdf_url}")
        response = requests.get(pdf_url, timeout=30, stream=True, cookies=cookies if cookies else None)
        response.raise_for_status()
        
        # Check if it's actually a PDF
        content_type = response.headers.get('content-type', '').lower()
        if 'pdf' not in content_type and not pdf_url.endswith('.pdf'):
            print("Warning: URL does not appear to be a PDF")
        
        # Save the PDF
        with open(pdf_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        
        print(f"PDF downloaded successfully from AIS")
        return pdf_path
    except Exception as e:
        print(f"Error downloading PDF from URL: {str(e)}")
        return None

def extract_citation_metadata(soup):
    """
    Extract volume, issue, pages, and journal name from the recommended citation div.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        
    Returns:
        dict: Dictionary with 'volume', 'issue', 'pages', 'journal' keys (values may be empty)
    """
    result = {'volume': '', 'issue': '', 'pages': '', 'journal': ''}
    
    citation_div = soup.find('div', id='recommended_citation')
    if not citation_div:
        return result
    
    # Extract journal name from <em> tag
    em_tag = citation_div.find('em')
    if em_tag:
        result['journal'] = em_tag.get_text(strip=True)
    
    # Get the full text content for parsing
    citation_text = citation_div.get_text()
    
    # Try to extract volume and issue
    # Pattern 1: "(49: 3)" format (volume: issue)
    vol_iss_match = re.search(r'\((\d+):\s*(\d+)\)', citation_text)
    if vol_iss_match:
        result['volume'] = vol_iss_match.group(1)
        result['issue'] = vol_iss_match.group(2)
    else:
        # Pattern 2: "Vol. 16 : Iss. 1" format
        vol_match = re.search(r'Vol\.?\s*(\d+)', citation_text)
        if vol_match:
            result['volume'] = vol_match.group(1)
        iss_match = re.search(r'Iss\.?\s*(\d+)', citation_text)
        if iss_match:
            result['issue'] = iss_match.group(1)
    
    # Try to extract pages
    # Pattern 1: "pp.917-952" or "pp.iii-xi"
    pages_match = re.search(r'pp\.?\s*([ivxlcdm\d]+-[ivxlcdm\d]+)', citation_text, re.IGNORECASE)
    if pages_match:
        result['pages'] = pages_match.group(1)
    else:
        # Pattern 2: Just page numbers like "917-952"
        pages_match = re.search(r'(\d+-\d+)', citation_text)
        if pages_match:
            result['pages'] = pages_match.group(1)
    
    return result

def extract_ais_metadata_from_html(soup, full_url):
    """
    Extract metadata from AIS eLibrary HTML page.
    
    Args:
        soup (BeautifulSoup): Parsed HTML content
        full_url (str): Full URL of the AIS page
        
    Returns:
        tuple: (metadata dict, publication type) or (None, None) if failed
    """
    if soup is None:
        return None, None
    
    metadata = {}
    
    # Extract title (usually in h1 or h2)
    title_elem = soup.find('h1') or soup.find('h2')
    if title_elem:
        metadata['title'] = title_elem.get_text(strip=True)
    
    # Extract authors from "Presenter Information" or "Authors" section
    authors = []
    institutions = []

    # Preferred: the structured author list (<ul class="author"><li><strong>Name</strong>, <em>Institution</em>)
    # Restricting to this list avoids picking up unrelated bold text elsewhere on the page (e.g. sidebar ISBN).
    for li in soup.select('ul.author > li'):
        name_elem = li.find(['strong', 'b'])
        if not name_elem:
            continue
        name_parts = name_elem.get_text(strip=True).split()
        if not name_parts:
            continue
        authors.append({'given': ' '.join(name_parts[:-1]), 'family': name_parts[-1]})
        inst_elem = li.find(['em', 'i'])
        if inst_elem:
            institution = inst_elem.get_text(strip=True)
            if institution:
                institutions.append(institution)

    # Fallback: look for "Presenter Information" or "Authors" heading
    presenter_heading = None
    if not authors:
        presenter_heading = soup.find(string=lambda text: text and 'Presenter Information' in text)
    if not authors and not presenter_heading:
        # Also try "Authors" heading (used on some AIS pages)
        presenter_heading = soup.find(string=lambda text: text and text.strip() == 'Authors')
    if presenter_heading:
        # Find the parent element (usually a heading tag)
        parent = presenter_heading.find_parent(['h2', 'h3', 'h4', 'div', 'section'])
        if parent:
            # Look for all bold/strong elements after the heading (these contain author names)
            for bold in parent.find_all_next(['b', 'strong'], limit=20):
                author_text = bold.get_text(strip=True)
                # Skip common non-author text
                skip_texts = ['Presenter Information', 'Authors', 'Follow', 'Paper Number', 'Paper Type', 
                              'Abstract', 'Comments', 'Recommended Citation', 'Download', 
                              'Author Connect Link', 'DOWNLOADS', 'Share', 'COinS', 'Paper',
                              'Additional Files', 'Additional files']
                if author_text and author_text not in skip_texts:
                    # Remove "Follow" if present
                    author_text = author_text.replace('Follow', '').strip()
                    if author_text:
                        # Try to find institution in the next sibling (often in italics or after comma)
                        institution = ""
                        # Check if there's italic text or em tag next to the bold tag
                        next_sibling = bold.find_next_sibling(['em', 'i'])
                        if next_sibling:
                            institution = next_sibling.get_text(strip=True).replace('Follow', '').strip()
                        else:
                            # Check if institution is in the same text after a comma
                            if ',' in author_text:
                                parts = author_text.split(',')
                                author_text = parts[0].strip()
                                institution = parts[1].strip() if len(parts) > 1 else ""
                        
                        # Split name into given and family
                        name_parts = author_text.split()
                        if len(name_parts) >= 2:
                            given = ' '.join(name_parts[:-1])
                            family = name_parts[-1]
                            authors.append({'given': given, 'family': family})
                            if institution:
                                institutions.append(institution)
                        elif len(name_parts) == 1 and len(name_parts[0]) > 2:
                            # Single name - might be last name only
                            authors.append({'given': '', 'family': name_parts[0]})
                            if institution:
                                institutions.append(institution)
                        # Stop if we've found reasonable number of authors
                        if len(authors) >= 10:
                            break
            # Stop searching after we've processed the presenter section
            if authors:
                pass  # Already found authors
    
    # Alternative: look for patterns like "Name, Institution_Follow" in the page
    if not authors:
        # Look for text patterns that match author format
        for elem in soup.find_all(['p', 'div', 'span']):
            text = elem.get_text(strip=True)
            # Pattern: "Name, Institution" followed by "Follow" or similar
            if text and '_' in text and any(x in text.lower() for x in ['university', 'college', 'school']):
                # Try to extract author names
                lines = text.split('\n')
                for line in lines:
                    line = line.strip()
                    if line and ',' in line:
                        parts = line.split(',')
                        name_part = parts[0].strip()
                        institution = parts[1].strip() if len(parts) > 1 else ""
                        name_parts = name_part.split()
                        if len(name_parts) >= 2:
                            given = ' '.join(name_parts[:-1])
                            family = name_parts[-1]
                            authors.append({'given': given, 'family': family})
                            if institution:
                                institutions.append(institution)
                            if len(authors) >= 10:
                                break
                if authors:
                    break
    
    metadata['author'] = authors if authors else []
    metadata['institutions'] = institutions if institutions else []
    
    # Extract paper number (maps to "number" field in templates)
    paper_number = extract_paper_number_from_html(soup)
    if paper_number:
        metadata['issue'] = paper_number  # "issue" maps to "number" in templates
    
    # Extract paper type
    paper_type = extract_paper_type_from_html(soup)
    if paper_type:
        metadata['paper_type'] = paper_type
    
    # Extract track info (if available)
    track_div = soup.find('div', id='track')
    if track_div:
        track_p = track_div.find('p')
        if track_p:
            track_text = track_p.get_text(strip=True)
            if track_text:
                metadata['track'] = track_text
    if not metadata.get('track'):
        # Conference pages show the track as the series title (e.g. "IS Development and Implementation")
        series_title = soup.find(id='series-title')
        if series_title:
            track_text = series_title.get_text(strip=True)
            if track_text:
                metadata['track'] = track_text

    # Extract comments (if available)
    comments_div = soup.find('div', id='comments')
    if comments_div:
        comments_p = comments_div.find('p')
        if comments_p:
            comments_text = comments_p.get_text(strip=True)
            if comments_text:
                metadata['comments'] = comments_text
    
    # Extract abstract: AIS pages put it in <div id="abstract"> (headed "Abstract" or "Description")
    abstract_div = soup.find('div', id='abstract')
    if abstract_div:
        paragraphs = [p.get_text(' ', strip=True) for p in abstract_div.find_all('p')]
        abstract_text = ' '.join(' '.join(p for p in paragraphs if p).split())
        if len(abstract_text) > 20:
            metadata['abstract'] = abstract_text

    # Fallback: find an "Abstract" heading and read the text after it
    abstract_heading = None
    if not metadata.get('abstract'):
        abstract_heading = soup.find(string=lambda text: text and 'Abstract' in text)
    if abstract_heading:
        parent = abstract_heading.find_parent(['h2', 'h3', 'h4', 'div', 'section'])
        if parent:
            # Find the next paragraph or div containing abstract text
            # Try to get all paragraphs until we hit another heading or section
            abstract_parts = []
            current = parent.find_next(['p', 'div'])
            while current:
                # Stop if we hit another heading
                if current.name in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
                    break
                text = current.get_text(strip=True)
                # Skip if it's too short or looks like a heading
                if text and len(text) > 10 and text not in ['Abstract', 'Paper Number', 'Paper Type']:
                    abstract_parts.append(text)
                # Move to next sibling
                current = current.find_next_sibling(['p', 'div'])
                # Limit to prevent going too far
                if len(abstract_parts) >= 5:
                    break
            
            if abstract_parts:
                # Join all abstract parts
                abstract_text = ' '.join(abstract_parts)
                # Clean up abstract text (remove extra whitespace)
                abstract_text = ' '.join(abstract_text.split())
                if abstract_text and len(abstract_text) > 20:  # Reasonable minimum length
                    metadata['abstract'] = abstract_text
            else:
                # Fallback: just get the first paragraph/div
                next_elem = parent.find_next(['p', 'div'])
                if next_elem:
                    abstract_text = next_elem.get_text(strip=True)
                    # Clean up abstract text (remove extra whitespace)
                    abstract_text = ' '.join(abstract_text.split())
                    if abstract_text and len(abstract_text) > 20:  # Reasonable minimum length
                        metadata['abstract'] = abstract_text
    
    # Extract year from URL or page
    # AIS URLs often contain year: e.g., amcis2025, icis2024
    year = None
    if full_url:
        year_match = re.search(r'(\d{4})', full_url)
        if year_match:
            year = int(year_match.group(1))
    
    # If not found in URL, try to extract from page
    if not year:
        year_elem = soup.find(string=lambda text: text and re.search(r'\b(19|20)\d{2}\b', text) if text else False)
        if year_elem:
            year_match = re.search(r'\b(19|20)\d{2}\b', year_elem)
            if year_match:
                year = int(year_match.group())
    
    # Extract conference/proceedings name (booktitle)
    booktitle = None
    # Look for conference name in breadcrumbs or headings
    breadcrumb = soup.find('nav', class_=lambda x: x and 'breadcrumb' in x.lower()) or \
                 soup.find(string=lambda text: text and ('Proceedings' in text or 'Conference' in text))
    if breadcrumb:
        if isinstance(breadcrumb, str):
            # Extract conference name
            if 'AMCIS' in breadcrumb:
                booktitle = 'AMCIS Proceedings'
            elif 'ICIS' in breadcrumb:
                booktitle = 'ICIS Proceedings'
            elif 'ECIS' in breadcrumb:
                booktitle = 'ECIS Proceedings'
            else:
                # Try to extract from breadcrumb text
                parts = breadcrumb.split()
                for i, part in enumerate(parts):
                    if 'Proceedings' in part and i > 0:
                        booktitle = ' '.join(parts[max(0, i-2):i+1])
                        break
        else:
            text = breadcrumb.get_text()
            if 'AMCIS' in text:
                booktitle = 'AMCIS Proceedings'
            elif 'ICIS' in text:
                booktitle = 'ICIS Proceedings'
            elif 'ECIS' in text:
                booktitle = 'ECIS Proceedings'
    
    # Set issued date
    if year:
        metadata['issued'] = {'date-parts': [[year]]}
    
    # Set container-title (booktitle for conferences)
    if booktitle:
        # Clean up booktitle - remove trailing colons
        booktitle = booktitle.rstrip(':').strip()
        metadata['container-title'] = booktitle
    
    # Determine if this is a journal or conference based on URL
    if is_ais_journal_url(full_url):
        metadata['type'] = 'Journal Article'
        pub_type = 'journal'
        
        # Extract volume, issue, pages, and journal name from recommended citation
        citation_data = extract_citation_metadata(soup)
        
        # Set journal name (container-title)
        if citation_data['journal']:
            metadata['container-title'] = citation_data['journal']
        elif not metadata.get('container-title'):
            # Fallback: try to extract journal name from the page
            journal_name_elem = soup.find('div', id='series-title') or soup.find('h1', class_='series-title')
            if journal_name_elem:
                metadata['container-title'] = journal_name_elem.get_text(strip=True)
        
        # Set volume, issue, and pages from citation
        if citation_data['volume']:
            metadata['volume'] = citation_data['volume']
        if citation_data['issue']:
            metadata['issue'] = citation_data['issue']
        if citation_data['pages']:
            metadata['page'] = citation_data['pages']
    else:
        metadata['type'] = 'Conference Proceedings'
        pub_type = 'conference'
    
    # Set URL
    metadata['URL'] = full_url
    
    # Extract DOI if available (though this function is for non-DOI cases)
    doi = extract_doi_from_html(soup)
    if doi:
        metadata['DOI'] = doi
    
    return metadata, pub_type

def process_ais_paper(ais_id, template_dir, markdown_output_dir, pdf_output_dir, skip_pdf=False, local_pdf=None, related_projects=None):
    """
    Process an AIS eLibrary paper: fetch metadata, download PDF, create note.
    
    Args:
        ais_id (str): AIS eLibrary paper ID, URL, or path
        template_dir (str): Directory containing templates
        markdown_output_dir (str): Directory for markdown output
        pdf_output_dir (str): Directory for PDF output
        skip_pdf (bool): Whether to skip PDF download
        local_pdf (str): Path to local PDF file
        related_projects (str): Related projects to add to the note
    """
    # Normalize the AIS input (handle both full URLs and shortened paths)
    normalized_path, full_url = normalize_ais_url(ais_id)
    
    print(f"Processing AIS eLibrary paper: {ais_id}")
    print(f"Normalized path: {normalized_path}")
    print(f"Full URL: {full_url}")
    
    # Fetch HTML from the AIS URL
    print("Fetching HTML from AIS eLibrary...")
    soup = fetch_ais_html(full_url)
    
    if soup is None:
        print("Failed to fetch HTML from AIS eLibrary")
        return
    
    # Try to download PDF from AIS website first (for both DOI and non-DOI cases)
    pdf_path = None
    if not skip_pdf and not local_pdf:
        print("Attempting to download PDF from AIS website...")
        pdf_url = extract_ais_pdf_url(soup, full_url)
        if pdf_url:
            pdf_path = download_pdf_from_url(pdf_url, "/tmp")
            if pdf_path:
                print(f"PDF downloaded from AIS website: {pdf_url}")
            else:
                print("Failed to download PDF from AIS website")
        else:
            print("No PDF download link found on AIS page")
    
    # Extract DOI from HTML
    doi = extract_doi_from_html(soup)
    
    if doi:
        print(f"Found DOI in AIS page: {doi}")
        # Use the same CrossRef API approach as with regular DOI processing
        metadata, pub_type = get_metadata_from_doi(doi)
        if metadata:
            # Successfully retrieved metadata from CrossRef
            print("Successfully retrieved metadata from CrossRef")
            # If we have a PDF from AIS, use it; otherwise try DOI-based download
            if pdf_path:
                # Use the AIS PDF we already downloaded
                process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                                 None, True, pdf_path, doi, related_projects)  # skip_pdf=True, local_pdf=pdf_path
            else:
                # Process with DOI-based PDF download
                process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                                 None, skip_pdf, local_pdf, doi, related_projects)
            return
        else:
            # DOI lookup failed, fall back to HTML extraction
            print("DOI lookup failed, falling back to HTML extraction...")
    else:
        print("No DOI found in AIS page.")
    
    # No DOI found or DOI lookup failed - extract metadata from HTML
    print("Extracting metadata from HTML...")
    metadata, pub_type = extract_ais_metadata_from_html(soup, full_url)
    
    if not metadata or not metadata.get('title'):
        print("Failed to extract sufficient metadata from AIS page")
        return
    
    print(f"Extracted metadata: {metadata.get('title', 'Unknown title')}")
    
    # Process metadata using the shared function
    # If we have a PDF from AIS, use it
    if pdf_path:
        process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                         None, True, pdf_path, None, related_projects)  # skip_pdf=True, local_pdf=pdf_path
    else:
        process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                         None, skip_pdf, local_pdf, None, related_projects)

def process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir, 
                     force_type=None, skip_pdf=False, local_pdf=None, doi=None, related_projects=None):
    """
    Process metadata to create Obsidian note: select template, handle PDF, create markdown.
    This is the core processing function that can be used by both DOI and AIS processing.
    
    Args:
        metadata (dict): Publication metadata
        pub_type (str): Publication type
        template_dir (str): Directory containing templates
        markdown_output_dir (str): Directory for markdown output
        pdf_output_dir (str): Directory for PDF output
        force_type (str): Force publication type (optional)
        skip_pdf (bool): Whether to skip PDF download
        local_pdf (str): Path to local PDF file (optional)
        doi (str): DOI string for PDF download (optional)
        related_projects (str): Related projects to add to the note (optional)
    """
    # Override publication type if forced
    if force_type:
        pub_type = force_type
        # Format the type consistently
        type_mapping = {
            "conference": "Conference Proceedings",
            "journal": "Journal Article",
            "book": "Book",
            "chapter": "Book Chapter",
            "misc": "Misc"
        }
        metadata["type"] = type_mapping.get(force_type, force_type.capitalize())
        print(f"Using type: {metadata['type']}")
    else:
        print(f"Using type: {metadata['type']}")

    # Check for required fields
    check_required_fields(metadata, pub_type)

    # Select template based on publication type
    template_mapping = {
        "conference": "conference_template.md",
        "journal": "journal_template.md",
        "book": "book_template.md",
        "chapter": "chapter_template.md",
        "misc": "misc_template.md"
    }
    template_path = os.path.join(template_dir, template_mapping.get(pub_type, "misc_template.md"))

    # Extract publication year from metadata
    pub_year = metadata.get("issued", {}).get("date-parts", [[None]])[0][0]

    # Clean and filter authors
    authors = metadata.get("author", [])
    valid_authors = []
    for author in authors:
        cleaned_name = clean_author_name(author)
        if cleaned_name:
            valid_authors.append(author)
    
    # For books, use editors as authors if no authors are present
    if metadata.get("type") == "Book" and not valid_authors:
        editors = metadata.get("editor", [])
        valid_editors = []
        for editor in editors:
            cleaned_name = clean_author_name(editor)
            if cleaned_name:
                valid_editors.append(editor)
        if valid_editors:
            valid_authors = valid_editors
    
    # Get first valid author for alias
    first_author = get_first_valid_author(valid_authors)
    alias = f"{first_author}{pub_year}"
    title = metadata.get("title", "")

    # Check if markdown file already exists anywhere in the output directory
    existing_file = check_paper_exists(markdown_output_dir, alias, title)
    if existing_file:
        print(f"Paper already exists at: {existing_file}")
        return

    # Handle PDF
    pdf_filename = None
    if local_pdf:
        # Use local PDF (always process if provided, regardless of skip_pdf)
        if os.path.splitext(local_pdf)[1].lower() not in LOCAL_FILE_EXTENSIONS:
            print(f"Warning: Local file must be a PDF or EPUB, skipping {local_pdf}")
        elif os.path.exists(local_pdf):
            pdf_filename = rename_and_copy_pdf(local_pdf, alias, pdf_output_dir, title)
            print(f"File copied to {pdf_output_dir}/{pdf_filename}")
        else:
            print(f"Warning: Local file not found at {local_pdf}")
    elif not skip_pdf and doi:
        # Download PDF using DOI
        print(f"Attempting to download PDF for DOI: {doi}")
        pdf_path = download_pdf_with_pypaperbot(doi, "/tmp")
        if pdf_path:
            pdf_filename = rename_and_copy_pdf(pdf_path, alias, pdf_output_dir, title)
            print(f"PDF moved to {pdf_output_dir}/{pdf_filename}")
        else:
            print("PDF not downloaded.")

    # Create and save markdown
    content, _ = fill_template(template_path, metadata, pdf_filename, pdf_output_dir, related_projects)
    saved_path = save_markdown(content, alias, markdown_output_dir, title)
    if saved_path:
        print(f"Note created and saved to {saved_path}")

    # Print BibTeX entry
    print("BibTeX entry:")
    bibtex = create_bibtex_string(metadata, alias)
    # Ensure proper ampersand handling in printed BibTeX
    bibtex = bibtex.replace("\\&amp;", "\\&")
    print(bibtex)

def process_doi(doi, template_dir, markdown_output_dir, pdf_output_dir, force_type=None, skip_pdf=False, local_pdf=None, related_projects=None):
    """
    Process a DOI: fetch metadata, download PDF, create note.
    """
    doi = normalize_doi(doi)

    # Fetch metadata
    metadata, pub_type = get_metadata_from_doi(doi)
    if not metadata:
        print("Exiting: Cannot proceed without metadata")
        exit(1)

    # Process metadata using the shared function
    process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                     force_type, skip_pdf, local_pdf, doi, related_projects)

def normalize_isbn(isbn):
    """
    Strip an "ISBN" prefix, hyphens and spaces, and return the ISBN-13 form.

    Returns:
        str: The ISBN-13, or None if the input is not a valid ISBN-10/ISBN-13
    """
    isbn = re.sub(r'^\s*isbn(-1[03])?:?\s*', '', isbn or '', flags=re.IGNORECASE)
    isbn = re.sub(r'[\s-]', '', isbn).upper()

    if re.fullmatch(r'\d{9}[\dX]', isbn):
        checksum = sum((10 - i) * (10 if c == 'X' else int(c)) for i, c in enumerate(isbn))
        if checksum % 11 != 0:
            return None
        isbn = '978' + isbn[:9]
        check = (10 - sum((3 if i % 2 else 1) * int(c) for i, c in enumerate(isbn)) % 10) % 10
        return isbn + str(check)

    if re.fullmatch(r'\d{13}', isbn):
        if sum((3 if i % 2 else 1) * int(c) for i, c in enumerate(isbn)) % 10 != 0:
            return None
        return isbn

    return None

BOOK_TYPES = ("book", "edited-book", "monograph", "reference-book")

def find_book_doi_by_isbn(isbn):
    """
    Look up the book-level DOI registered for an ISBN in CrossRef.
    CrossRef also lists the book's chapters under the same ISBN, so only book types are accepted.

    Returns:
        str: The book DOI, or None if CrossRef has no book record for this ISBN
    """
    try:
        response = requests.get(
            "https://api.crossref.org/works",
            params={"filter": f"isbn:{isbn}", "rows": 100, "select": "DOI,type"},
            timeout=30,
        )
        response.raise_for_status()
        items = response.json().get("message", {}).get("items", [])
    except Exception as e:
        print(f"CrossRef ISBN lookup failed: {e}")
        return None

    for item in items:
        if item.get("type") in BOOK_TYPES and item.get("DOI"):
            return item["DOI"]
    return None

def get_metadata_from_open_library(isbn):
    """
    Fetch book metadata for an ISBN from Open Library and convert it to the citeproc-like shape.

    Returns:
        tuple: (metadata dict, "book") or (None, None) if the ISBN is unknown
    """
    try:
        response = requests.get(
            "https://openlibrary.org/api/books",
            params={"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"},
            timeout=30,
        )
        response.raise_for_status()
        book = response.json().get(f"ISBN:{isbn}")
    except Exception as e:
        print(f"Open Library lookup failed: {e}")
        return None, None

    if not book:
        return None, None

    title = book.get("title", "")
    if book.get("subtitle"):
        title = f"{title}: {book['subtitle']}"

    authors = []
    for author in book.get("authors", []):
        author_obj = _parse_person_name_to_author(author.get("name", ""))
        if author_obj:
            authors.append(author_obj)

    metadata = {
        "type": "book",
        "title": title,
        "author": authors,
        "ISBN": [isbn],
        "publisher": ", ".join(p.get("name", "") for p in book.get("publishers", []) if p.get("name")),
        "publisher-location": ", ".join(p.get("name", "") for p in book.get("publish_places", []) if p.get("name")),
        "URL": book.get("url", ""),
    }

    year_match = re.search(r'\b(1[5-9]\d\d|20\d\d)\b', book.get("publish_date", ""))
    if year_match:
        metadata["issued"] = {"date-parts": [[int(year_match.group(1))]]}

    # The "data" view omits the edition; the edition record has it
    try:
        edition = requests.get(f"https://openlibrary.org/isbn/{isbn}.json", timeout=30).json()
        if edition.get("edition_name"):
            metadata["edition"] = edition["edition_name"]
    except Exception:
        pass

    return metadata, "book"

def process_isbn(isbn, template_dir, markdown_output_dir, pdf_output_dir, force_type=None, skip_pdf=False, local_pdf=None, related_projects=None):
    """
    Process an ISBN: prefer the book's CrossRef DOI (richer metadata, PDF download),
    otherwise fall back to Open Library metadata.
    """
    isbn13 = normalize_isbn(isbn)
    if not isbn13:
        print(f"Exiting: '{isbn}' is not a valid ISBN-10 or ISBN-13")
        exit(1)
    print(f"Processing ISBN: {isbn13}")

    doi = find_book_doi_by_isbn(isbn13)
    if doi:
        print(f"Found DOI for ISBN in CrossRef: {doi}")
        metadata, pub_type = get_metadata_from_doi(doi)
        if metadata:
            process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                             force_type, skip_pdf, local_pdf, doi, related_projects)
            return
        print("Could not fetch metadata for the DOI; trying Open Library...")

    metadata, pub_type = get_metadata_from_open_library(isbn13)
    if not metadata:
        print("Exiting: ISBN not found in CrossRef or Open Library")
        exit(1)
    print("Successfully retrieved metadata from Open Library")
    metadata, pub_type = classify_publication_type(metadata)

    # Without a DOI there is no PDF to download; a local PDF is still used
    process_metadata(metadata, pub_type, template_dir, markdown_output_dir, pdf_output_dir,
                     force_type, skip_pdf, local_pdf, None, related_projects)

def _parse_person_name_to_author(author_text):
    """
    Best-effort conversion of a human name string to the author dict format.
    """
    if not author_text:
        return None
    cleaned = " ".join(author_text.split()).strip()
    if not cleaned:
        return None
    # Reject non-person author strings that are commonly URLs/handles
    lowered = cleaned.lower()
    if lowered.startswith("http://") or lowered.startswith("https://") or "www." in lowered:
        return None
    parts = cleaned.split(" ")
    if len(parts) == 1:
        return {"given": "", "family": parts[0]}
    return {"given": " ".join(parts[:-1]), "family": parts[-1]}

def fetch_web_metadata(url):
    """
    Fetch a webpage and extract minimal metadata for misc notes.
    Returns (metadata_dict, pub_type) where pub_type is always 'misc' on success.
    """
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123 Safari/537.36"
        }
        resp = requests.get(url, timeout=20, headers=headers)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.content, "html.parser")

        # Title preference order: og:title -> <title> -> h1
        title = ""
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = og_title["content"].strip()
        if not title and soup.title and soup.title.string:
            title = soup.title.string.strip()
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text(strip=True)
        if not title:
            title = url

        # Author: common meta tags
        author = ""
        for meta in (
            soup.find("meta", attrs={"name": "author"}),
            soup.find("meta", property="article:author"),
            soup.find("meta", property="og:article:author"),
        ):
            if meta and meta.get("content"):
                author = meta["content"].strip()
                break
        # Some sites put social/profile URLs in "author" meta; treat those as unusable.
        if author and _parse_person_name_to_author(author) is None:
            author = ""

        def _extract_author_from_jsonld():
            scripts = soup.find_all("script", attrs={"type": "application/ld+json"})
            for s in scripts:
                raw = s.string
                if not raw or not raw.strip():
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue

                def iter_nodes(node):
                    if node is None:
                        return
                    if isinstance(node, list):
                        for it in node:
                            yield from iter_nodes(it)
                    elif isinstance(node, dict):
                        yield node
                        # schema.org sometimes nests in @graph
                        if "@graph" in node:
                            yield from iter_nodes(node.get("@graph"))

                for node in iter_nodes(data):
                    if not isinstance(node, dict):
                        continue
                    t = node.get("@type") or node.get("type")
                    # @type can be list or str
                    types = t if isinstance(t, list) else [t]
                    types = [x for x in types if isinstance(x, str)]
                    if not any(x in {"Article", "NewsArticle", "ReportageNewsArticle", "BlogPosting"} for x in types):
                        continue

                    a = node.get("author")
                    if not a:
                        continue
                    # author can be string, dict, or list
                    candidates = []
                    if isinstance(a, str):
                        candidates = [a]
                    elif isinstance(a, dict):
                        name = a.get("name") or a.get("headline")
                        if isinstance(name, str):
                            candidates = [name]
                    elif isinstance(a, list):
                        for it in a:
                            if isinstance(it, str):
                                candidates.append(it)
                            elif isinstance(it, dict):
                                name = it.get("name")
                                if isinstance(name, str):
                                    candidates.append(name)
                    for c in candidates:
                        c = " ".join(str(c).split()).strip()
                        if c:
                            return c
            return ""

        # JSON-LD is often the most reliable author source
        if not author:
            author = _extract_author_from_jsonld()

        # Fallback: look for a byline like "Von <Name>"
        if not author:
            page_text = soup.get_text(" ", strip=True)
            # Prefer patterns that include a date after the byline (common on German news sites).
            m = re.search(r"\bVon\s+(.{2,80}?)\s+\d{2}\.\d{2}\.\d{4}(?:,|\b)", page_text)
            if m:
                candidate = " ".join(m.group(1).split()).strip().strip(",|-")
                author = candidate
            else:
                # More general fallback if no date is present nearby.
                m = re.search(r"\bVon\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß\-. ]{2,60})\b", page_text)
                if m:
                    author = " ".join(m.group(1).split()).strip()

        # Published date: article:published_time, date, or time[datetime]
        published = ""
        for meta in (
            soup.find("meta", property="article:published_time"),
            soup.find("meta", attrs={"name": "date"}),
            soup.find("meta", attrs={"name": "pubdate"}),
        ):
            if meta and meta.get("content"):
                published = meta["content"].strip()
                break
        if not published:
            time_el = soup.find("time")
            if time_el and time_el.get("datetime"):
                published = str(time_el.get("datetime")).strip()

        # Convert published to issued date-parts [[YYYY, M, D]] if possible
        issued = None
        if published:
            # Keep it permissive: match YYYY-MM-DD anywhere
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", published)
            if m:
                issued = {"date-parts": [[int(m.group(1)), int(m.group(2)), int(m.group(3))]]}

        if not issued:
            today = datetime.today()
            issued = {"date-parts": [[today.year, today.month, today.day]]}

        metadata = {
            "type": "Misc",
            "title": title,
            "issued": issued,
            "URL": url,
            "author": [],
        }

        author_obj = _parse_person_name_to_author(author)
        if author_obj:
            metadata["author"] = [author_obj]

        return metadata, "misc"
    except Exception as e:
        print(f"Error fetching web metadata from {url}: {str(e)}")
        return None, None

def process_web(url, template_dir, markdown_output_dir, pdf_output_dir, related_projects=None):
    """
    Process a website URL as a misc note.
    """
    # Normalize common user inputs like "www.example.com/..." to a valid URL.
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, flags=re.IGNORECASE):
        url = "https://" + url

    print(f"Processing website: {url}")
    metadata, pub_type = fetch_web_metadata(url)
    if not metadata:
        print("Exiting: Cannot proceed without web metadata")
        exit(1)
    process_metadata(
        metadata,
        pub_type,
        template_dir,
        markdown_output_dir,
        pdf_output_dir,
        force_type="misc",
        skip_pdf=True,
        local_pdf=None,
        doi=None,
        related_projects=related_projects,
    )

def read_directories():
    """
    Read directory paths from directories.txt.
    
    Returns:
        dict: Dictionary of directory paths
        
    Raises:
        SystemExit: If directories.txt is missing or required paths are not found
    """
    required_dirs = ['markdown_dir', 'pdf_dir']
    directories = {}
    
    try:
        with open('directories.txt', 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    key, value = line.split('=', 1)
                    key = key.strip()
                    value = value.strip()
                    directories[key] = value
    except FileNotFoundError:
        print("Error: directories.txt not found")
        print("Please create a directories.txt file with the following format:")
        print("markdown_dir=/path/to/your/obsidian/notes/")
        print("pdf_dir=/path/to/your/papers/")
        exit(1)
    
    # Check for missing required directories
    missing_dirs = [dir for dir in required_dirs if dir not in directories]
    if missing_dirs:
        print(f"Error: Missing required directories in directories.txt: {', '.join(missing_dirs)}")
        print("Please ensure directories.txt contains all required paths:")
        print("markdown_dir=/path/to/your/obsidian/notes/")
        print("pdf_dir=/path/to/your/papers/")
        exit(1)
    
    return directories

def main():
    """Main function to parse arguments and process DOI."""
    # Read directories from file
    directories = read_directories()
    
    parser = argparse.ArgumentParser(description='Process a DOI and create Obsidian notes with optional PDF download.')
    parser.add_argument('-doi', help='The DOI to process')
    parser.add_argument('-ais', help='AIS eLibrary paper ID or URL to process')
    parser.add_argument('-isbn', help='The ISBN (10 or 13 digits) of a book to process')
    parser.add_argument('-web', help='Website URL to store using misc template')
    parser.add_argument('--markdown-dir', default=directories['markdown_dir'],
                      help=f'Directory for markdown output (default: {directories["markdown_dir"]})')
    parser.add_argument('--pdf-dir', default=directories['pdf_dir'],
                      help=f'Directory for PDF output (default: {directories["pdf_dir"]})')
    parser.add_argument('--force-type', choices=['conference', 'journal', 'book', 'chapter', 'misc'],
                      help='Force the DOI or ISBN to be treated as a specific type')
    parser.add_argument('--skip-pdf', action='store_true', help='Skip PDF download and only create markdown')
    parser.add_argument('--local-pdf', help='Path to a local PDF or EPUB file to use instead of downloading')
    parser.add_argument('--related-projects', help='Related projects to add to the note (e.g., "[[Project A]], [[Project B]]")')

    parser.add_argument('-readinglist', action='store_true',
                      help='Add "[[Reading_List]]" to the related projects of the note')

    args = parser.parse_args()

    # Append the reading list project to any explicitly given related projects
    if args.readinglist:
        reading_list = "[[Reading_List]]"
        if not args.related_projects:
            args.related_projects = reading_list
        elif reading_list not in args.related_projects:
            args.related_projects = f"{args.related_projects}, {reading_list}"

    # Process website if --web flag is provided
    if args.web:
        process_web(
            args.web,
            TEMPLATE_DIR,
            args.markdown_dir,
            args.pdf_dir,
            args.related_projects,
        )
    # Process AIS eLibrary paper if -ais flag is provided
    elif args.ais:
        process_ais_paper(
            args.ais,
            TEMPLATE_DIR,  # Use hard-coded template directory
            args.markdown_dir,
            args.pdf_dir,
            args.skip_pdf,
            args.local_pdf,
            args.related_projects
        )
    # Process DOI if -doi flag is provided
    elif args.doi:
        process_doi(
        args.doi,
        TEMPLATE_DIR,  # Use hard-coded template directory
        args.markdown_dir,
        args.pdf_dir,
        args.force_type,
        args.skip_pdf,
        args.local_pdf,
        args.related_projects
    )
    # Process ISBN if -isbn flag is provided
    elif args.isbn:
        process_isbn(
            args.isbn,
            TEMPLATE_DIR,
            args.markdown_dir,
            args.pdf_dir,
            args.force_type,
            args.skip_pdf,
            args.local_pdf,
            args.related_projects
        )
    else:
        parser.error('Either -doi, -isbn, -ais, or -web must be provided')

if __name__ == "__main__":
    main()