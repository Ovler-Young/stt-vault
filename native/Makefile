CXX ?= g++
CXXFLAGS ?= -O3 -std=c++20 -Wall -Wextra -Wno-missing-field-initializers -pthread
ORT_INC ?= third_party/onnxruntime
ORT_LIB_DIR ?=
RPATH ?= $$ORIGIN/../lib

LDFLAGS := -pthread
ifneq ($(strip $(ORT_LIB_DIR)),)
LDFLAGS += -L$(ORT_LIB_DIR)
endif
ifneq ($(strip $(RPATH)),)
LDFLAGS += -Wl,-rpath,'$(RPATH)'
endif
LDLIBS := -lonnxruntime

all: stt-diarize

stt-diarize: stt_diarize.cpp
	$(CXX) $(CXXFLAGS) -I$(ORT_INC) stt_diarize.cpp -o $@ $(LDFLAGS) $(LDLIBS)

clean:
	rm -f stt-diarize *.o

.PHONY: all clean
