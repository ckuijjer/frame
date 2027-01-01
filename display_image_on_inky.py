import platform
import os
import threading
from PIL import Image, ImageOps, ImageFile

# Whatever actually lands on the physical display gets saved here too, so
# the frontend's "current picture" card has something to show - saved in
# display_image_on_inky() itself (not the file-path wrapper) since that's
# the one choke point every render path (news, upload, overscan) goes
# through, and it's the already-resized/padded image, i.e. exactly what's
# on screen, not whatever source file/aspect ratio was passed in.
CURRENT_IMAGE_PATH = os.path.join("images", "current.png")

# The web server and the OpenDisplay receiver run in different threads, only
# one of them can use the display at a time
DISPLAY_LOCK = threading.Lock()

# OpenDisplay's order of the 7 colours, which differs from the Inky's own
OPENDISPLAY_COLORS = {
    "BLACK": (0, 0, 0),
    "WHITE": (255, 255, 255),
    "YELLOW": (255, 255, 0),
    "RED": (255, 0, 0),
    "BLUE": (0, 0, 255),
    "GREEN": (0, 255, 0),
    "ORANGE": (255, 140, 0),
}

def display_image_from_file_on_inky(image_path: str):
    """
    Display an image on the Inky Impression if the OS is Linux.
    If the OS is not Linux, print a message that the image will not be displayed.
    
    Args:
        image_path (str): The path to the image file to display.
    """
    if platform.system() != 'Linux':
        print(f"Cannot display image on Inky Impression: Not running on Linux. Image path: {image_path}")
        return
    
    # Check if the image file exists
    if not os.path.exists(image_path):
        raise FileNotFoundError(f"Image file {image_path} not found")

    print(f'Displaying {image_path}')
    image = Image.open(image_path)

    display_image_on_inky(image)

def display_image_on_inky(image: Image):
    if platform.system() != 'Linux':
        print(f"Cannot display image on Inky Impression: Not running on Linux.")
        return

    with DISPLAY_LOCK:
        from inky.auto import auto  # Only import inky if running on Linux
        inky = auto()

        SATURATION = 0.5
        BORDER_COLOR = inky.WHITE
        RESAMPLING = Image.BICUBIC

        # Resize the image to fit the Inky display's resolution
        resized_image = ImageOps.pad(image, inky.resolution, method=RESAMPLING, color=BORDER_COLOR)

        # Set image on the Inky display
        inky.set_image(resized_image, saturation=SATURATION)
        inky.set_border(BORDER_COLOR)
        inky.show()

        os.makedirs(os.path.dirname(CURRENT_IMAGE_PATH), exist_ok=True)
        resized_image.save(CURRENT_IMAGE_PATH)

def display_opendisplay_frame_on_inky(frame: bytes):
    """
    Display a frame sent by an OpenDisplay client: 4 bits per pixel, the left
    pixel first. It's already dithered, so it goes to the display unchanged.
    """
    if platform.system() != 'Linux':
        print("Cannot display frame on Inky Impression: Not running on Linux.")
        return

    import numpy
    from inky.auto import auto  # Only import inky if running on Linux

    with DISPLAY_LOCK:
        inky = auto()
        width, height = inky.resolution

        packed = numpy.frombuffer(frame, dtype=numpy.uint8)
        pixels = numpy.stack((packed >> 4, packed & 0x0F), axis=1).reshape((height, width))

        # Unknown colour codes become white
        inky_codes = numpy.full(16, inky.WHITE, dtype=numpy.uint8)
        rgb = numpy.full((16, 3), 255, dtype=numpy.uint8)
        for code, (name, color) in enumerate(OPENDISPLAY_COLORS.items()):
            inky_codes[code] = getattr(inky, name)
            rgb[code] = color

        inky.buf = inky_codes[pixels]
        inky.set_border(inky.WHITE)
        inky.show()

        os.makedirs(os.path.dirname(CURRENT_IMAGE_PATH), exist_ok=True)
        Image.fromarray(rgb[pixels]).save(CURRENT_IMAGE_PATH)
